"""Market order execution.

A market order fills immediately at the slippage-adjusted (and
optionally book-impact-adjusted) price. This module owns the full
execution path: quote fetch → price adjustment → fee calculation →
position update → ledger → settlement → events.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING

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

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext
    from ..infrastructure.idempotency import Claim

logger = logging.getLogger(__name__)

_QTY_EPSILON = 1e-9


def execute(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    time_in_force: str,
    product_type: ProductType = ProductType.DELIVERY,
    idempotency: Claim | None = None,
) -> Order:
    """Fill immediately at slippage-adjusted market price.

    ``idempotency``: when given, the key is claimed in the same write
    transaction as the order row (see
    :class:`~papertrade_india.infrastructure.idempotency.Claim`); a key
    already committed raises ``KeyAlreadyClaimed`` and nothing is written.
    The key is checked as the transaction's first statement, before
    cash or shares move, so a losing duplicate never trips a funds or
    shares error meant for a genuinely new order.

    The per-order notional and position caps (buys, at the execution
    price including slippage) and per-product sellable shares (sells)
    are re-checked inside the write transaction, so two concurrent
    orders that each passed the submission-time check cannot together
    breach a cap or oversell. A failure raises and writes nothing.

    The price comes from :func:`market_fill_price`, so a locked book or
    real provider depth (with no synthetic tail) too shallow for ``qty``
    raises :class:`InsufficientLiquidityError` and an execution price
    outside the daily band raises
    :class:`PriceBandViolation`, both before anything is written. Market
    orders have no partial state: they fill in full or not at all.
    """
    price = market_fill_price(ctx, symbol, qty, side)

    order_id = uuid.uuid4().hex[:12]
    now = ctx.now_iso()
    fee_engine = ctx.fee_engine_for(now)
    fees = fee_engine.calculate(side, qty, price, ctx.default_exchange,
                                product_type=product_type)

    with ctx.persistence.transaction() as conn:
        if idempotency is not None:
            idempotency.check(conn)
        realized_pl = _write_market_fill(
            ctx, conn, order_id=order_id, symbol=symbol, qty=qty, side=side,
            price=price, fees=fees.total, time_in_force=time_in_force,
            product_type=product_type, now=now, idempotency=idempotency,
        )

    ctx.drain_pending_events()
    _log_fill(side, qty, symbol, price, fees.total, realized_pl)

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (order_id, ctx.account_id),
        ).fetchone()
    assert row is not None, "order disappeared after commit"
    return _state.row_to_order(row)


def _write_market_fill(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    *,
    order_id: str,
    symbol: str,
    qty: float,
    side: OrderSide,
    price: float,
    fees: float,
    time_in_force: str,
    product_type: ProductType,
    now: str,
    idempotency: Claim | None = None,
) -> float:
    """Write one immediate market fill inside the caller's transaction.

    Re-checks the buy caps / sell inventory first (raising before any
    write), then cash, position, order row, trade, settlement and
    events. Shared by :func:`execute` and :func:`square_off_sell` so both
    leave identical records. Returns the realized P&L.
    """
    position_existed_before = _state.symbol_position_qty(ctx, conn, symbol) > 0
    if side == OrderSide.BUY:
        ctx.risk_engine.check_fill(
            _state.risk_context(ctx, conn, side, symbol, qty, price),
        )
        _state.apply_buy(ctx, conn, symbol, qty, price, fees, now,
                         order_id=order_id)
        realized_pl = 0.0
    else:
        realized_pl = _state.apply_sell(ctx, conn, symbol, qty, price,
                                        fees, now, order_id=order_id,
                                        product_type=product_type)

    _state.record(
        ctx, conn,
        order_id=order_id, symbol=symbol, side=side, qty=qty,
        order_type=OrderType.MARKET, status=OrderStatus.FILLED,
        filled_qty=qty, filled_avg_price=price, limit_price=None,
        fees_paid=fees, realized_pl=realized_pl,
        time_in_force=time_in_force, created_at=now, filled_at=now,
        product_type=product_type,
    )
    if idempotency is not None:
        idempotency.take(conn, order_id)
    _state.record_trade(
        ctx, conn, order_id=order_id, symbol=symbol, side=side,
        qty=qty, price=price, fees=fees,
        realized_pl=realized_pl, executed_at=now,
    )
    _maybe_settle_trade(ctx, conn, side=side, symbol=symbol, qty=qty,
                        cash_credit=qty * price - fees,
                        product_type=product_type, now=now)

    ctx.emit(conn, event_type="order_submitted", order_id=order_id,
             payload={"symbol": symbol, "side": side.value, "qty": qty,
                      "order_type": OrderType.MARKET.value})
    ctx.emit(conn, event_type="order_filled", order_id=order_id,
             payload={"symbol": symbol, "side": side.value, "qty": qty,
                      "fill_price": price, "fees_paid": fees})

    qty_after = _state.symbol_position_qty(ctx, conn, symbol)
    order_for_events = Order(
        id=order_id, symbol=symbol, exchange=ctx.default_exchange,
        side=side, qty=qty, order_type=OrderType.MARKET,
        status=OrderStatus.FILLED, filled_qty=qty,
        filled_avg_price=price, limit_price=None,
        fees_paid=fees, realized_pl=realized_pl,
    )
    _state.emit_position_events(ctx, conn, order_for_events,
                                position_existed_before, qty_after)
    return realized_pl


def _release_queues(ctx: BrokerContext, symbol: str) -> None:
    """Drop the queue levels of ``symbol`` no open limit rests at any
    more (after a commit that may have ended one, see
    :func:`orders.book_helpers.release_limit_queues`)."""
    from .book_helpers import release_limit_queues  # noqa: PLC0415

    release_limit_queues(ctx, (symbol,))


def _log_fill(side: OrderSide, qty: float, symbol: str, price: float,
              fees: float, realized_pl: float) -> None:
    """Log a committed market fill."""
    if side == OrderSide.SELL:
        logger.info("FILL %s %s %s @ ₹%.2f (fees ₹%.2f, realized P&L ₹%.2f)",
                    side.value.upper(), qty, symbol, price, fees, realized_pl)
    else:
        logger.info("FILL %s %s %s @ ₹%.2f (fees ₹%.2f)",
                    side.value.upper(), qty, symbol, price, fees)


def square_off_sell(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    *,
    carried_over_only: bool = False,
) -> float:
    """Sell up to ``qty`` open INTRADAY shares of ``symbol`` at market.

    The intraday square-off's sale. Priced by :func:`market_fill_price`
    for ``qty`` before the write transaction (no provider call holds the
    write lock). Inside the transaction the symbol's open intraday
    balance (:func:`orders.state.square_off_qty`) is recomputed and
    ``min(balance, qty)`` is sold, so a concurrent square-off pass or a
    user's intraday sell that committed after the caller read its
    exposure cannot make this sale take delivery shares. When nothing is
    open any more, nothing is sold. If fewer shares are sold than were
    priced, the price is the one quoted for ``qty`` (a book walk for
    more shares is never better for a sell).

    ``carried_over_only``: cap the sale at the intraday shares bought in
    an earlier session (:func:`orders.state.carried_over_square_off_qty`,
    recomputed in the transaction) instead of all open intraday shares,
    so closing yesterday's leftovers never sells today's shares early.

    Once no intraday shares of the symbol remain open, the symbol's open
    INTRADAY bracket exit legs are cancelled in the same transaction
    (:func:`orders.state.cancel_intraday_bracket_legs`): there is
    nothing left for them to close, and left open they would wait to
    sell delivery shares.

    Returns the quantity sold (0.0 when nothing was open).
    """
    side = OrderSide.SELL
    product_type = ProductType.INTRADAY
    price = market_fill_price(ctx, symbol, qty, side)

    order_id = uuid.uuid4().hex[:12]
    now = ctx.now_iso()
    fee_engine = ctx.fee_engine_for(now)
    sell_qty = 0.0
    fees_total = realized_pl = 0.0
    with ctx.persistence.transaction() as conn:
        open_qty = (
            _state.carried_over_square_off_qty(ctx, conn, symbol)
            if carried_over_only
            else _state.square_off_qty(ctx, conn, symbol)
        )
        if min(qty, open_qty) > _QTY_EPSILON:
            sell_qty = min(qty, open_qty)
            fees_total = fee_engine.calculate(
                side, sell_qty, price, ctx.default_exchange,
                product_type=product_type,
            ).total
            realized_pl = _write_market_fill(
                ctx, conn, order_id=order_id, symbol=symbol, qty=sell_qty,
                side=side, price=price, fees=fees_total, time_in_force="DAY",
                product_type=product_type, now=now,
            )
        if _state.intraday_open_qty(ctx, conn, symbol) <= _QTY_EPSILON:
            _state.cancel_intraday_bracket_legs(ctx, conn, symbol)
    ctx.drain_pending_events()
    _release_queues(ctx, symbol)
    if sell_qty:
        _log_fill(side, sell_qty, symbol, price, fees_total, realized_pl)
    return sell_qty


def market_fill_price(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    quote: FillQuote | None = None,
) -> float:
    """The price a market execution of ``qty`` would fill at right now.

    The single pricing path for every market execution: plain market
    orders, market-entry bracket parents, AMOs, triggered stops (bracket
    stop legs included) and the intraday square-off. Checks run in this
    order, all from one quote snapshot (nothing is fetched again
    part-way through):

    1. Snapshot: one :class:`FillQuote` (``quote``, or fetched here).
    2. Freshness: the stale and real-time guards
       (:func:`orders.book_helpers.require_fresh_quote`).
    3. Locked side: own side quoted and nothing on the contra side,
       either per a real depth ladder or, with no ladder, with the last
       price at the band limit the order runs into
       (:func:`orders.book_helpers.require_contra_liquidity`). A bare
       one-sided quote away from the band is not locked.
    4. Band-filtered book walk (book simulator on, quote with both a bid
       and an ask): levels outside the daily band are dropped, real and
       synthetic, then the rest is walked
       (:func:`orders.book_helpers.maybe_apply_book_impact`). With the
       simulator off, or without both a bid and an ask, the price is the
       last price adjusted by the configured :class:`SlippageConfig`.
    5. Depth decision: only real provider depth with no synthetic level
       left declines an order larger than it; a book that is (partly)
       synthetic prices the excess at its worst remaining level.
    6. Final band check on the resulting price
       (:func:`orders.book_helpers.require_price_in_band`).

    Call it before the write transaction; it never writes.

    ``quote``: a snapshot the caller already took (a stop's trigger
    quote); fetched here when omitted. The guards run on it either way.

    Raises :class:`StalePriceRejected`, :class:`InsufficientLiquidityError`
    (locked side, or real depth holds fewer than ``qty`` shares inside
    the band) or :class:`PriceBandViolation` (no book level inside the
    band, or the final price outside it).
    """
    from .book_helpers import (  # noqa: PLC0415
        band_limits,
        fetch_fill_quote,
        maybe_apply_book_impact,
        require_contra_liquidity,
        require_fresh_quote,
        require_price_in_band,
        symbol_microstructure,
    )

    if quote is None:
        quote = fetch_fill_quote(ctx, symbol)
    require_fresh_quote(ctx, symbol, quote)
    last_price = quote.price
    mq = quote.book
    if mq is not None:
        tick, _, _ = symbol_microstructure(ctx, symbol)
        require_contra_liquidity(
            symbol, side, qty, mq,
            band=band_limits(ctx, symbol, quote.prev_close), tick_size=tick,
        )
    price = apply_slippage(
        ctx.slippage_config,
        side=side,
        order_type=OrderType.MARKET,
        last_price=last_price,
        symbol=symbol,
    )
    if ctx.book_sim.config.enabled and mq is not None:
        price = maybe_apply_book_impact(ctx, symbol=symbol, qty=qty,
                                        side=side, last_price=last_price,
                                        market_quote=mq,
                                        fallback_price=price)
    require_price_in_band(ctx, symbol, price, quote.prev_close)
    return price


def fill_pending_market(
    ctx: BrokerContext,
    order_id: str,
    *,
    price: float | None = None,
    quote: FillQuote | None = None,
) -> None:
    """Fill a PENDING market order (bracket parent or AMO) at current price.

    Also the fill path of a triggered STOP_MARKET, including a bracket's
    stop-loss leg. Reuses the standard execution path so fees/ledger/
    events flow through canonical code.

    The price comes from :func:`market_fill_price`, before the write
    transaction (never hold the write lock across a provider call), so
    the band, locked-side and book-size checks apply here too. ``price``
    lets a caller that just priced the same order pass that price
    instead of re-quoting (a market-entry bracket no longer comes
    through here: it fills in its own submission transaction, see
    :func:`orders.bracket.queue`).
    ``quote`` lets a caller hand over the snapshot it already decided on
    (a stop's trigger quote) so the fill is guarded and priced from that
    same quote rather than a second fetch.

    Two kinds of refusal, on purpose:

    - Market and clock conditions (:class:`PriceBandViolation`,
      :class:`InsufficientLiquidityError`, :class:`StalePriceRejected`,
      and :class:`IntradayCutoffError` for an INTRADAY buy after the
      square-off cutoff) raise before the transaction and leave the
      order PENDING, because a later quote or session may clear them.
      The watcher retries on later ticks: a triggered stop's fill, and
      AMOs on every REGULAR tick of the session.
    - Account state: inside the transaction the order row is re-read (a
      lost race returns silently, as before) and the fill is revalidated
      against the current position and cash with
      :func:`orders.state.revalidate_fill` (for a buy, including the
      per-order notional cap at this fill price, which is what holds a
      buy stop or an AMO priced at submission below its fill; for an
      INTRADAY bracket stop leg, what its own bracket still holds,
      never more than the symbol's open intraday balance). Before
      that, an INTRADAY bracket stop leg larger than that (some of the
      bracket's shares were sold by hand) is shrunk to it and filled at
      that size, its ``qty`` rewritten to match
      (:func:`orders.state.bracket_exit_fill_qty`); only a leg whose
      bracket has no intraday shares open is refused. A failure
      commits the order
      to a terminal state with ``rejection_reason`` (cancelling a bracket
      parent's children) and raises :class:`OrderRejectedAtFill` after
      the commit, instead of leaving it PENDING to fail again every tick.
    """
    from ..domain.exceptions import OrderRejectedAtFill  # noqa: PLC0415

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (order_id, ctx.account_id),
        ).fetchone()
    if row is None:
        return
    order = _state.row_to_order(row)
    if order.status != OrderStatus.PENDING:
        return

    _state.require_intraday_entry_open(ctx, order.symbol, order.side,
                                       order.product_type)
    if price is None:
        price = market_fill_price(ctx, order.symbol, order.qty, order.side,
                                  quote=quote)

    now = ctx.now_iso()
    fee_engine = ctx.fee_engine_for(now)
    rejection: Exception | None = None

    with ctx.persistence.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (order_id, ctx.account_id),
        ).fetchone()
        if row is None or row["status"] != OrderStatus.PENDING.value:
            return
        order = _state.row_to_order(row)
        fill_qty = _state.bracket_exit_fill_qty(ctx, conn, order, order.qty)
        if fill_qty < order.qty:
            # Some of the bracket's intraday shares were already sold:
            # close the rest and record the order as that size.
            order = replace(order, qty=fill_qty)
        fees = fee_engine.calculate(order.side, order.qty, price,
                                    ctx.default_exchange,
                                    product_type=order.product_type)
        try:
            _state.revalidate_fill(
                ctx, conn, order.side, order.symbol, order.qty, price,
                fees.total, order.product_type, order=order,
            )
        except _state.FILL_REVALIDATION_ERRORS as e:
            # Commit the rejection (raising here would roll it back).
            _state.reject_at_fill(ctx, conn, order, e)
            rejection = e
        else:
            _apply_pending_fill(ctx, conn, order, price, fees.total, now)

    ctx.drain_pending_events()
    # A bracket leg's fill cancels its LIMIT sibling (OCO), and a
    # rejected parent cancels its children: drop their queue levels.
    _release_queues(ctx, order.symbol)
    if rejection is not None:
        raise OrderRejectedAtFill(
            f"Order {order_id} rejected at fill: {rejection}"
        ) from rejection


def _apply_pending_fill(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    price: float,
    fees: float,
    now: str,
) -> None:
    """Write a validated full fill of a pending market order.

    ``order.qty`` is written back too: a bracket exit leg shrunk to what
    its bracket still holds is recorded at the size it filled.
    """
    conn.execute(
        "UPDATE orders SET status = ?, qty = ?, filled_qty = ?, "
        "filled_avg_price = ?, fees_paid = ?, filled_at = ? "
        "WHERE id = ? AND account_id = ?",
        (
            OrderStatus.FILLED.value, order.qty, order.qty, price,
            fees, now, order.id, ctx.account_id,
        ),
    )

    position_existed = _state.symbol_position_qty(ctx, conn, order.symbol) > 0
    if order.side == OrderSide.BUY:
        _state.apply_buy(ctx, conn, order.symbol, order.qty, price,
                         fees, now, order_id=order.id)
        realized_pl = 0.0
    else:
        realized_pl = _state.apply_sell(ctx, conn, order.symbol, order.qty,
                                        price, fees, now,
                                        order_id=order.id,
                                        product_type=order.product_type)
    if realized_pl != 0.0:
        conn.execute(
            "UPDATE orders SET realized_pl = ? WHERE id = ?",
            (realized_pl, order.id),
        )
    _state.record_trade(
        ctx, conn, order_id=order.id, symbol=order.symbol,
        side=order.side, qty=order.qty, price=price,
        fees=fees, realized_pl=realized_pl, executed_at=now,
    )
    _maybe_settle_trade(ctx, conn, side=order.side, symbol=order.symbol,
                        qty=order.qty,
                        cash_credit=order.qty * price - fees,
                        product_type=order.product_type, now=now)

    qty_after = _state.symbol_position_qty(ctx, conn, order.symbol)
    ctx.emit(conn, event_type="order_filled", order_id=order.id,
             payload={"symbol": order.symbol, "side": order.side.value,
                      "qty": order.qty, "fill_price": price,
                      "fees_paid": fees,
                      "is_bracket_parent": True})
    _state.emit_position_events(ctx, conn, order, position_existed, qty_after)

    if order.parent_order_id is not None:
        _state.cancel_bracket_siblings(ctx, conn, order)


# ── Helpers ───────────────────────────────────────────────────────────


def _maybe_settle_trade(
    ctx: BrokerContext,
    conn,
    side: OrderSide,
    symbol: str,
    qty: float,
    cash_credit: float,
    product_type: ProductType,
    now: str,
) -> None:
    """Enqueue a T+1 row for delivery trades; no-op for intraday/T+0."""
    from datetime import datetime as _dt  # noqa: PLC0415

    from ..execution.settlement import SettlementMode  # noqa: PLC0415

    if product_type != ProductType.DELIVERY:
        return
    if ctx.settlement.mode != SettlementMode.T_PLUS_1:
        return
    trade_date = _dt.fromisoformat(now).date()
    now_dt = _dt.fromisoformat(now)
    if side == OrderSide.SELL:
        ctx.settlement.enqueue_sell(
            conn, account_id=ctx.account_id, symbol=symbol, qty=qty,
            cash_credit=cash_credit, trade_date=trade_date, now=now_dt,
        )
    else:
        ctx.settlement.enqueue_buy(
            conn, account_id=ctx.account_id, symbol=symbol, qty=qty,
            trade_date=trade_date, now=now_dt,
        )


__all__ = ["execute", "market_fill_price", "fill_pending_market", "square_off_sell"]
