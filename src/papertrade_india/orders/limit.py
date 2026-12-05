"""Limit order queueing and fill execution.

Two entry points:

- :func:`queue` — persist a new PENDING limit order and, with the book
  simulator on, record the queue ahead of it at its price.
- :func:`fill` — called by :class:`LimitOrderWatcher` when the market
  crosses the limit price; handles partial fills, bracket OCO, and
  settlement.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING

from ..domain.exceptions import OrderNoLongerPending, OrderRejectedAtFill
from ..domain.models import (
    FillQuote,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    ProductType,
)
from ..execution.slippage import apply_slippage
from . import state as _state
from .book_helpers import (
    band_limits,
    maybe_join_book_queue,
    release_limit_queues,
    require_contra_liquidity,
    require_fresh_quote,
    require_price_in_band,
    symbol_microstructure,
)
from .market import _maybe_settle_trade

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext
    from ..execution.fees import IndianFeeEngine
    from ..infrastructure.idempotency import Claim

logger = logging.getLogger(__name__)

# Statuses a fill may still advance.
_OPEN_STATUSES = (OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value)


def queue(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    limit_price: float,
    time_in_force: str,
    product_type: ProductType = ProductType.DELIVERY,
    idempotency: Claim | None = None,
) -> Order:
    """Persist a new PENDING limit order.

    ``idempotency``: when given, the key is claimed in the same write
    transaction as the order row (see
    :class:`~papertrade_india.infrastructure.idempotency.Claim`); a key
    already committed raises ``KeyAlreadyClaimed`` and nothing is written.
    """
    order_id = uuid.uuid4().hex[:12]
    now = ctx.now_iso()

    with ctx.persistence.transaction() as conn:
        _state.record(
            ctx, conn,
            order_id=order_id, symbol=symbol, side=side, qty=qty,
            order_type=OrderType.LIMIT, status=OrderStatus.PENDING,
            filled_qty=0.0, filled_avg_price=None, limit_price=limit_price,
            fees_paid=0.0, realized_pl=0.0, time_in_force=time_in_force,
            created_at=now, filled_at=None, product_type=product_type,
        )
        if idempotency is not None:
            idempotency.take(conn, order_id)
        ctx.emit(conn, event_type="order_submitted", order_id=order_id,
                 payload={"symbol": symbol, "side": side.value, "qty": qty,
                          "order_type": OrderType.LIMIT.value,
                          "limit_price": limit_price,
                          "product_type": product_type.value})

    if ctx.book_sim.config.enabled:
        maybe_join_book_queue(ctx, symbol, side, limit_price)

    ctx.drain_pending_events()
    logger.info("QUEUE LIMIT %s %s %s @ ₹%.2f",
                side.value.upper(), qty, symbol, limit_price)

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (order_id, ctx.account_id),
        ).fetchone()
    assert row is not None
    return _state.row_to_order(row)


def fill(
    ctx: BrokerContext,
    order: Order,
    fill_price: float | FillQuote,
    fill_qty: float | None = None,
    *,
    auction: bool = False,
) -> None:
    """Called by :class:`LimitOrderWatcher` when market crosses limit price.

    ``fill_price``: the :class:`FillQuote` snapshot the watcher saw cross
    the limit, or a bare price (legacy callers). With a snapshot, its
    freshness is checked here (``enforce_fresh_prices`` /
    ``enforce_real_time``, raising :class:`StalePriceRejected` before
    any write and leaving the order open), the fill is priced from its
    ``price`` and the band check uses its ``prev_close``, so the quote
    that triggered the fill is the one that prices it. A bare price is
    band-checked against a freshly fetched previous close, as before.

    Locked side: when the snapshot carries a book that is locked against
    the order (see :func:`orders.book_helpers.require_contra_liquidity`:
    a depth ladder with nothing on the contra side, or no ladder, no
    contra price and the last price at the band limit), the fill is
    refused with :class:`InsufficientLiquidityError` before any write,
    the same rule as a market order, and the order stays open for a
    later tick. Triggered STOP_LIMITs and limit bracket legs fill here
    too. Book depth does not cap a limit fill, and a bare price has no
    book, so it is never refused this way. Whether the queue ahead of a
    limit lets it fill at exactly its price is decided by the caller
    before calling here (the watcher, see
    :func:`orders.book_helpers.limit_queue_allows_fill`), not by this
    function.

    ``auction``: for a caller that crosses resting orders itself and
    hands over a snapshot whose ``price`` is the matched price and whose
    book supplies the previous close. (The pre-open auction no longer
    fills through here: it applies all legs of a match in one
    transaction with :func:`fill_in_transaction`.) An auction fill is
    a cross between resting orders, not a trade against the displayed
    book, so the locked-side check is skipped (otherwise one matched
    leg could be refused while its counter-leg fills) and so are the
    freshness guards (the price comes from the orders' limits, not from
    a quote).
    The band check still applies, to both legs alike.

    Intraday cutoff: an INTRADAY buy raises :class:`IntradayCutoffError`
    before any write between the square-off cutoff and the close
    (:func:`orders.state.intraday_entry_closed`). The order is left open
    and untouched: as a DAY order it expires at the close, a GTT one may
    fill in a later session before that session's cutoff.

    Race-safety: ``order`` is only a pointer (its ``id``). The current
    order row is re-read as the first statement of the write
    transaction (``BEGIN IMMEDIATE`` holds the write lock, so no other
    fill can commit in between), and remaining qty, cumulative fees,
    average price and status are all derived from that row. Two
    watchers that selected the same order therefore each add their own
    slice instead of overwriting one another. Raises
    :class:`OrderNoLongerPending` when the row is no longer pending or
    partially filled so the watcher can skip and move on.

    Slippage on limit fills is opt-in (``SlippageConfig.apply_to_limits``).
    Default behavior fills at the supplied ``fill_price``.

    Partial fills: ``fill_qty`` (if provided and < the *current*
    remaining qty) marks the order as ``PARTIALLY_FILLED`` and updates
    ``filled_qty`` rather than transitioning to ``FILLED``.

    Fees: each slice pays the order's cumulative fees minus what earlier
    slices paid (:func:`_slice_fees`), so per-order flat components (DP,
    flat brokerage, the brokerage cap) are charged once per order, not
    once per slice.

    Fill-time revalidation: in the same transaction, before anything is
    written, the slice is re-checked against the current position and
    cash (:func:`orders.state.revalidate_fill`: for buys the per-order
    notional cap on the whole order at this price, position caps and
    funds; for sells per-product sellable shares, and for an INTRADAY
    bracket target leg what its own bracket still holds, never more
    than the symbol's open intraday balance). Such a leg whose slice is
    larger than that (some of the bracket's shares were sold by hand) is
    first shrunk to it and filled as its final slice, with the order's
    ``qty`` rewritten to what it filled; it is refused only when its
    bracket has no intraday shares open (see :func:`_open_slice`). On failure
    the order is committed to a
    terminal state with ``rejection_reason`` (see
    :func:`orders.state.reject_at_fill`) and :class:`OrderRejectedAtFill`
    is raised after the commit.

    Queue clean-up: once the order is filled in full or rejected, its
    book-queue level is dropped after the commit unless another open
    limit still rests there (:func:`orders.book_helpers.release_limit_queues`).

    Price band: the fill price (after any limit slippage) is checked
    against today's daily band before the transaction. The watcher fills
    at the last price, which can sit past the band even when the limit
    does not (or the limit was validated against an earlier day's
    close). A refusal raises :class:`PriceBandViolation` and leaves the
    order open for a later tick: the price may come back inside, so it
    is not a terminal fill-time rejection.
    """
    _state.require_intraday_entry_open(ctx, order.symbol, order.side,
                                       order.product_type)
    quote = fill_price if isinstance(fill_price, FillQuote) else None
    if quote is not None and not auction:
        require_fresh_quote(ctx, order.symbol, quote)
        if quote.book is not None:
            tick, _, _ = symbol_microstructure(ctx, order.symbol)
            require_contra_liquidity(
                order.symbol, order.side, order.qty - order.filled_qty,
                quote.book, kind="limit",
                band=band_limits(ctx, order.symbol, quote.prev_close),
                tick_size=tick,
            )
    last_price = quote.price if quote is not None else fill_price
    adjusted_price = apply_slippage(
        ctx.slippage_config,
        side=order.side,
        order_type=OrderType.LIMIT,
        last_price=last_price,
        limit_price=order.limit_price,
        symbol=order.symbol,
    )
    if quote is not None:
        require_price_in_band(ctx, order.symbol, adjusted_price,
                              quote.prev_close)
    else:
        require_price_in_band(ctx, order.symbol, adjusted_price)
    now = ctx.now_iso()
    fee_engine = ctx.fee_engine_for(now)
    rejection: Exception | None = None

    with ctx.persistence.transaction() as conn:
        # From here on ``order`` is the committed state, not the
        # caller's snapshot (a bracket sibling's qty may have shrunk too).
        order, slice_qty, terminal = _open_slice(ctx, conn, order.id,
                                                 fill_qty)
        if slice_qty <= 0:
            return

        slice_fees = _slice_fees(fee_engine, order, slice_qty, adjusted_price)

        try:
            _state.revalidate_fill(
                ctx, conn, order.side, order.symbol, slice_qty,
                adjusted_price, slice_fees, order.product_type, order=order,
            )
        except _state.FILL_REVALIDATION_ERRORS as e:
            # Commit the rejection (raising here would roll it back).
            _state.reject_at_fill(ctx, conn, order, e)
            rejection = e
        else:
            new_filled_qty = _apply_slice(
                ctx, conn, order, slice_qty, adjusted_price, slice_fees,
                terminal, now,
            )

    ctx.drain_pending_events()
    if terminal or rejection is not None:
        # The order (and any OCO sibling or child cancelled with it) no
        # longer rests at its level.
        release_limit_queues(ctx, (order.symbol,))

    if rejection is not None:
        raise OrderRejectedAtFill(
            f"Order {order.id} rejected at fill: {rejection}"
        ) from rejection

    if terminal:
        logger.info("LIMIT FILL %s %s %s @ ₹%.2f (limit was ₹%.2f)",
                    order.side.value.upper(), order.qty, order.symbol,
                    adjusted_price, order.limit_price)
    else:
        logger.info("LIMIT PARTIAL %s %s/%s %s @ ₹%.2f (limit was ₹%.2f)",
                    order.side.value.upper(),
                    slice_qty, order.qty - new_filled_qty + slice_qty,
                    order.symbol, adjusted_price, order.limit_price)


def fill_in_transaction(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order_id: str,
    price: float,
    fill_qty: float | None,
    now: str,
) -> tuple[Order, float]:
    """Validate and write one limit slice inside the caller's transaction.

    The building block for a caller that must apply several fills
    together or not at all (the pre-open auction applies every leg of
    one symbol's match this way, in one write transaction). ``price``
    is the execution price as is: no slippage, band, freshness,
    locked-side or intraday-cutoff check is made here, those are the
    caller's to run before the transaction.

    In order: re-read the order row on ``conn`` (raises
    :class:`OrderNoLongerPending` when it is no longer open or has
    nothing left), size the slice as :func:`fill` does (``fill_qty`` or
    the remainder), price its fees, revalidate it against the state on
    ``conn`` (:func:`orders.state.revalidate_fill`, which sees what
    earlier fills in the same transaction wrote) and write it. A failed
    revalidation raises one of
    :data:`orders.state.FILL_REVALIDATION_ERRORS` before this slice
    writes anything, and, unlike :func:`fill`, records no rejection: the
    caller decides whether to roll back what it already applied and how
    to end the order (:func:`orders.state.reject_at_fill`).

    Events are queued on ``ctx`` as they are written; the caller drains
    them after its commit, or discards them if it rolls back.

    Returns the order row as read (before this slice) and the slice
    quantity written.
    """
    order, slice_qty, terminal = _open_slice(ctx, conn, order_id, fill_qty)
    if slice_qty <= 0:
        raise OrderNoLongerPending(
            f"Order {order_id} has nothing left to fill; skip"
        )
    slice_fees = _slice_fees(ctx.fee_engine_for(now), order, slice_qty, price)
    _state.revalidate_fill(
        ctx, conn, order.side, order.symbol, slice_qty, price, slice_fees,
        order.product_type, order=order,
    )
    _apply_slice(ctx, conn, order, slice_qty, price, slice_fees, terminal,
                 now)
    return order, slice_qty


def _open_slice(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order_id: str,
    fill_qty: float | None,
) -> tuple[Order, float, bool]:
    """Re-read an open order in the fill transaction and size its slice.

    Returns ``(order, slice_qty, terminal)``. The slice is ``fill_qty``,
    or the whole remainder (terminal) when ``fill_qty`` is ``None`` or
    covers it. An INTRADAY bracket exit leg is held to what its own
    bracket still holds, never more than the symbol's open intraday
    balance (:func:`orders.state.bracket_exit_fill_qty`): a slice larger
    than that becomes a final slice of exactly that much, and
    the returned order's ``qty`` is its filled quantity plus that slice,
    which :func:`_apply_slice` writes back, so the order ends FILLED for
    what it actually sold.

    Raises :class:`OrderNoLongerPending` when the row is gone, no longer
    open, or has nothing left to fill.
    """
    row = conn.execute(
        "SELECT * FROM orders WHERE id = ? AND account_id = ?",
        (order_id, ctx.account_id),
    ).fetchone()
    if row is None or row["status"] not in _OPEN_STATUSES:
        raise OrderNoLongerPending(
            f"Order {order_id} is no longer pending; skip"
        )
    order = _state.row_to_order(row)

    remaining = order.qty - order.filled_qty
    if remaining <= 0:
        raise OrderNoLongerPending(
            f"Order {order_id} has nothing left to fill; skip"
        )
    if fill_qty is None or fill_qty >= remaining:
        slice_qty = remaining
        terminal = True
    else:
        slice_qty = fill_qty
        terminal = False
    capped = _state.bracket_exit_fill_qty(ctx, conn, order, slice_qty)
    if capped < slice_qty:
        slice_qty = capped
        terminal = True
        order = replace(order, qty=order.filled_qty + capped)
    return order, slice_qty, terminal


def _slice_fees(
    fee_engine: IndianFeeEngine,
    order: Order,
    slice_qty: float,
    price: float,
) -> float:
    """Fees for one slice: whole-order fees so far minus fees already paid.

    ``order`` is the row read in the fill transaction. Pricing the
    cumulative fill as one order is what makes DP, flat brokerage and
    the brokerage cap per-order; turnover-based components come out the
    same either way. Floored at 0: a fee-schedule change between slices
    could otherwise produce a refund.
    """
    filled = order.filled_qty + slice_qty
    avg = (
        order.filled_qty * (order.filled_avg_price or 0.0) + slice_qty * price
    ) / filled
    cumulative = fee_engine.calculate(order.side, filled, avg, order.exchange,
                                      product_type=order.product_type)
    return max(0.0, round(cumulative.total - order.fees_paid, 2))


def _apply_slice(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    slice_qty: float,
    price: float,
    slice_fees: float,
    terminal: bool,
    now: str,
) -> float:
    """Write one validated slice: order row, cash, position, trade,
    settlement, events, bracket OCO. ``order`` is the row read in this
    transaction (its ``qty`` is written back, so a bracket exit leg
    shrunk by :func:`_open_slice` keeps a consistent row). Returns the
    new cumulative ``filled_qty``."""
    new_filled_qty = order.filled_qty + slice_qty
    prior_total = order.filled_qty * (order.filled_avg_price or 0.0)
    new_avg_fill = (prior_total + slice_qty * price) / new_filled_qty
    new_status = OrderStatus.FILLED if terminal else OrderStatus.PARTIALLY_FILLED
    cumulative_fees = order.fees_paid + slice_fees

    position_existed_before = (
        _state.symbol_position_qty(ctx, conn, order.symbol) > 0
    )

    if order.side == OrderSide.BUY:
        _state.apply_buy(ctx, conn, order.symbol, slice_qty, price,
                         slice_fees, now, order_id=order.id)
        slice_realized_pl = 0.0
    else:
        slice_realized_pl = _state.apply_sell(
            ctx, conn, order.symbol, slice_qty, price, slice_fees, now,
            order_id=order.id, product_type=order.product_type,
        )

    conn.execute(
        "UPDATE orders SET status = ?, qty = ?, filled_qty = ?, "
        "filled_avg_price = ?, fees_paid = ?, realized_pl = ?, "
        "filled_at = ? "
        "WHERE id = ? AND account_id = ?",
        (
            new_status.value, order.qty, new_filled_qty, new_avg_fill,
            cumulative_fees, order.realized_pl + slice_realized_pl,
            now if terminal else None,
            order.id, ctx.account_id,
        ),
    )

    _state.record_trade(
        ctx, conn, order_id=order.id, symbol=order.symbol,
        side=order.side, qty=slice_qty, price=price,
        fees=slice_fees, realized_pl=slice_realized_pl, executed_at=now,
    )
    _maybe_settle_trade(
        ctx, conn, side=order.side, symbol=order.symbol, qty=slice_qty,
        cash_credit=slice_qty * price - slice_fees,
        product_type=order.product_type, now=now,
    )

    position_qty_after = _state.symbol_position_qty(ctx, conn, order.symbol)
    _state.emit_position_events(ctx, conn, order,
                                position_existed_before, position_qty_after)

    if order.parent_order_id is not None:
        _state.rebalance_bracket_sibling_qty(ctx, conn, order, new_filled_qty)
        if terminal:
            _state.cancel_bracket_siblings(ctx, conn, order)

    if terminal:
        ctx.emit(conn, event_type="order_filled", order_id=order.id,
                 payload={"symbol": order.symbol, "side": order.side.value,
                          "qty": new_filled_qty, "fill_price": price,
                          "fees_paid": cumulative_fees})
    else:
        ctx.emit(conn, event_type="order_partially_filled", order_id=order.id,
                 payload={"symbol": order.symbol, "side": order.side.value,
                          "slice_qty": slice_qty, "filled_qty": new_filled_qty,
                          "remaining_qty": order.qty - new_filled_qty,
                          "slice_price": price})
    return new_filled_qty


__all__ = ["queue", "fill", "fill_in_transaction"]
