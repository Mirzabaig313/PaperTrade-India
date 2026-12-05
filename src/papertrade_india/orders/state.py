"""Order-state persistence and position helpers.

Owns every operation that touches the ``orders``, ``trades``, and
``positions`` tables directly:

- Inserting order and trade rows
- Hydrating rows back into :class:`Order` dataclasses
- Applying buy/sell fills to positions and the cash ledger
- Cancelling, expiring, and squaring-off orders
- Emitting position-boundary events (opened / closed)
- Resolving the current position qty for a symbol
- Per-product sellable inventory and fill-time revalidation

All functions take ``ctx`` (:class:`BrokerContext`) as their first
argument so they can be tested without standing up the full broker.
"""

from __future__ import annotations

import bisect
import json
import logging
import sqlite3
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING

from ..domain.exceptions import (
    RETRYABLE_FILL_REFUSALS,
    InsufficientFundsError,
    InsufficientSharesError,
    IntradayCutoffError,
    RiskViolation,
)
from ..domain.models import (
    Exchange,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    ProductType,
)
from ..domain.rules.risk import RiskContext
from ..execution.settlement import SettlementMode
from ..infrastructure import ledger as _ledger
from ..infrastructure.market_hours import IST, NSE_OPEN
from ..infrastructure.symbols import normalize_symbol

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable

    from .._context import BrokerContext

logger = logging.getLogger(__name__)

_QTY_EPSILON = 1e-9


# ── Row insert helpers ────────────────────────────────────────────────


def record(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order_id: str,
    symbol: str,
    side: OrderSide,
    qty: float,
    order_type: OrderType,
    status: OrderStatus,
    filled_qty: float,
    filled_avg_price: float | None,
    limit_price: float | None,
    fees_paid: float,
    realized_pl: float,
    time_in_force: str,
    created_at: str,
    filled_at: str | None = None,
    stop_price: float | None = None,
    target_price: float | None = None,
    parent_order_id: str | None = None,
    product_type: ProductType = ProductType.DELIVERY,
    triggered_at: str | None = None,
) -> None:
    """Insert one row into the ``orders`` table."""
    conn.execute(
        "INSERT INTO orders "
        "(id, account_id, symbol, exchange, side, qty, order_type, "
        "status, filled_qty, filled_avg_price, limit_price, fees_paid, "
        "realized_pl, time_in_force, created_at, filled_at, "
        "stop_price, target_price, parent_order_id, product_type, "
        "triggered_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "?, ?, ?, ?, ?)",
        (
            order_id,
            ctx.account_id,
            symbol,
            ctx.default_exchange.value,
            side.value,
            qty,
            order_type.value,
            status.value,
            filled_qty,
            filled_avg_price,
            limit_price,
            fees_paid,
            realized_pl,
            time_in_force,
            created_at,
            filled_at,
            stop_price,
            target_price,
            parent_order_id,
            product_type.value,
            triggered_at,
        ),
    )


def record_trade(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order_id: str,
    symbol: str,
    side: OrderSide,
    qty: float,
    price: float,
    fees: float,
    realized_pl: float,
    executed_at: str,
) -> None:
    """Insert one row into the ``trades`` table."""
    conn.execute(
        "INSERT INTO trades "
        "(id, order_id, account_id, symbol, side, qty, price, fees, "
        "realized_pl, executed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            uuid.uuid4().hex[:12],
            order_id,
            ctx.account_id,
            symbol,
            side.value,
            qty,
            price,
            fees,
            realized_pl,
            executed_at,
        ),
    )


def row_to_order(row: sqlite3.Row) -> Order:
    """Hydrate an :class:`Order` from a SQLite row.

    Handles legacy rows that lack the newer realism columns gracefully.
    """
    cols = set(row.keys())
    return Order(
        id=row["id"],
        symbol=row["symbol"],
        exchange=Exchange(row["exchange"]),
        side=OrderSide(row["side"]),
        qty=row["qty"],
        order_type=OrderType(row["order_type"]),
        status=OrderStatus(row["status"]),
        filled_qty=row["filled_qty"] or 0.0,
        filled_avg_price=row["filled_avg_price"],
        limit_price=row["limit_price"],
        fees_paid=row["fees_paid"] or 0.0,
        realized_pl=row["realized_pl"] or 0.0,
        time_in_force=row["time_in_force"] or "DAY",
        created_at=datetime.fromisoformat(row["created_at"]),
        filled_at=(
            datetime.fromisoformat(row["filled_at"])
            if row["filled_at"] else None
        ),
        cancelled_at=(
            datetime.fromisoformat(row["cancelled_at"])
            if row["cancelled_at"] else None
        ),
        expired_at=(
            datetime.fromisoformat(row["expired_at"])
            if row["expired_at"] else None
        ),
        rejection_reason=row["rejection_reason"],
        stop_price=row["stop_price"] if "stop_price" in cols else None,
        target_price=row["target_price"] if "target_price" in cols else None,
        parent_order_id=(
            row["parent_order_id"] if "parent_order_id" in cols else None
        ),
        product_type=ProductType(
            row["product_type"]
            if "product_type" in cols and row["product_type"]
            else ProductType.DELIVERY.value,
        ),
        triggered_at=(
            datetime.fromisoformat(row["triggered_at"])
            if "triggered_at" in cols and row["triggered_at"] else None
        ),
    )


# ── Position helpers ──────────────────────────────────────────────────


def symbol_position_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
) -> float:
    """Return the current qty for (account_id, symbol), or 0.0."""
    row = conn.execute(
        "SELECT qty FROM positions WHERE account_id = ? AND symbol = ?",
        (ctx.account_id, symbol),
    ).fetchone()
    return row["qty"] if row else 0.0


def emit_position_events(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    qty_before: bool,
    qty_after: float,
) -> None:
    """Emit position_opened / position_closed at zero-crossing boundaries.

    ``qty_before`` is a bool (held / not held); we only care about the
    open/close edges.
    """
    if not qty_before and qty_after > 0:
        ctx.emit(
            conn,
            event_type="position_opened",
            order_id=order.id,
            payload={"symbol": order.symbol, "qty": qty_after},
        )
    elif qty_before and qty_after <= _QTY_EPSILON:
        ctx.emit(
            conn,
            event_type="position_closed",
            order_id=order.id,
            payload={"symbol": order.symbol},
        )


def apply_buy(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
    qty: float,
    price: float,
    fees: float,
    now: str,
    order_id: str | None = None,
) -> None:
    """Deduct cash, update or create the position.

    ``avg_cost`` includes fees: the new per-share cost basis is
    ``(old_qty*old_avg + qty*price + fees) / new_qty``. This means
    ``qty * avg_cost`` always equals total cash spent on the position,
    and a later sell's realized P&L — computed as
    ``(price - avg_cost) * qty - sell_fees`` — naturally accounts for
    *both* sides of fees over the round-trip.

    Ledger: writes two cash-movement rows (buy_principal, buy_fees)
    so ``sum(movements) == account.cash`` stays an exact invariant.
    """
    principal = qty * price
    cost = principal + fees
    cash = conn.execute(
        "SELECT cash FROM account WHERE account_id = ?",
        (ctx.account_id,),
    ).fetchone()["cash"]

    if cost > cash:
        raise InsufficientFundsError(
            f"Need ₹{cost:,.2f} (incl fees ₹{fees:.2f}), have ₹{cash:,.2f}"
        )

    conn.execute(
        "UPDATE account SET cash = cash - ? WHERE account_id = ?",
        (cost, ctx.account_id),
    )

    _ledger.record(
        conn,
        account_id=ctx.account_id,
        amount=-principal,
        reason="buy_principal",
        recorded_at_iso=now,
        order_id=order_id,
        symbol=symbol,
    )
    if fees != 0:
        _ledger.record(
            conn,
            account_id=ctx.account_id,
            amount=-fees,
            reason="buy_fees",
            recorded_at_iso=now,
            order_id=order_id,
            symbol=symbol,
        )

    existing = conn.execute(
        "SELECT qty, avg_cost FROM positions "
        "WHERE account_id = ? AND symbol = ?",
        (ctx.account_id, symbol),
    ).fetchone()

    if existing:
        old_qty = existing["qty"]
        old_avg = existing["avg_cost"]
        new_qty = old_qty + qty
        new_avg = ((old_avg * old_qty) + (price * qty) + fees) / new_qty
        conn.execute(
            "UPDATE positions SET qty = ?, avg_cost = ? "
            "WHERE account_id = ? AND symbol = ?",
            (new_qty, new_avg, ctx.account_id, symbol),
        )
    else:
        avg_cost = (price * qty + fees) / qty
        conn.execute(
            "INSERT INTO positions "
            "(account_id, symbol, exchange, qty, avg_cost, entry_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                ctx.account_id, symbol, ctx.default_exchange.value,
                qty, avg_cost, now,
            ),
        )


def apply_sell(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
    qty: float,
    price: float,
    fees: float,
    now: str,
    order_id: str | None = None,
    *,
    product_type: ProductType | None = None,
) -> float:
    """Credit cash, update or close position. Returns realized P&L.

    Inventory guard: with ``product_type`` the sale may only take
    shares that :func:`sellable_qty` allows for that product (so an
    INTRADAY sell cannot consume unsettled DELIVERY shares). Every order
    path passes it; ``None`` keeps the legacy total-shares check for
    external callers. Runs before any write, so the raise leaves the
    transaction clean.

    Realized P&L = ``(price - avg_cost) * qty - sell_fees``. Because
    ``avg_cost`` already includes prorated buy-side fees, this is the
    true round-trip P&L net of all fees.

    Ledger: writes two cash-movement rows (sell_principal positive,
    sell_fees negative) so ``sum(movements) == account.cash`` stays
    exact across round-trips.
    """
    existing = conn.execute(
        "SELECT qty, avg_cost FROM positions "
        "WHERE account_id = ? AND symbol = ?",
        (ctx.account_id, symbol),
    ).fetchone()

    if not existing or existing["qty"] < qty:
        held = existing["qty"] if existing else 0
        raise InsufficientSharesError(
            f"Want to sell {qty} of {symbol}, hold {held}"
        )
    if product_type is not None:
        _require_sellable(ctx, conn, symbol, qty, product_type)

    old_qty = existing["qty"]
    avg_cost = existing["avg_cost"]
    principal = qty * price
    proceeds = principal - fees
    realized_pl = (price - avg_cost) * qty - fees

    conn.execute(
        "UPDATE account SET cash = cash + ?, "
        "realized_pl_total = realized_pl_total + ? "
        "WHERE account_id = ?",
        (proceeds, realized_pl, ctx.account_id),
    )

    _ledger.record(
        conn,
        account_id=ctx.account_id,
        amount=principal,
        reason="sell_principal",
        recorded_at_iso=now,
        order_id=order_id,
        symbol=symbol,
    )
    if fees != 0:
        _ledger.record(
            conn,
            account_id=ctx.account_id,
            amount=-fees,
            reason="sell_fees",
            recorded_at_iso=now,
            order_id=order_id,
            symbol=symbol,
        )

    new_qty = old_qty - qty
    if new_qty <= _QTY_EPSILON:
        conn.execute(
            "DELETE FROM positions "
            "WHERE account_id = ? AND symbol = ?",
            (ctx.account_id, symbol),
        )
    else:
        conn.execute(
            "UPDATE positions SET qty = ? "
            "WHERE account_id = ? AND symbol = ?",
            (new_qty, ctx.account_id, symbol),
        )

    return realized_pl


# ── Inventory and fill-time revalidation ──────────────────────────────


def intraday_open_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
) -> float:
    """INTRADAY shares bought and not yet sold (see :func:`_intraday_balances`).

    Read from ``trades`` rather than ``orders.filled_qty`` so slices of
    orders that later ended CANCELLED or REJECTED still count, and over
    every day rather than today only, so intraday shares a missed or
    refused square-off left open stay intraday (never deliverable) until
    a later pass closes them.
    """
    return _intraday_balances(ctx, conn, symbol).get(symbol, 0.0)


def _share_ratio_actions(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None,
) -> list[tuple[str, int, str, float, int | None]]:
    """Splits and bonuses applied to this account's positions, in order.

    Returns ``(applied_at, rowid, symbol, factor, trade_mark)`` where
    ``factor`` is what the action multiplied the position's quantity by.
    Read from the ``corporate_action`` events: one is written, in the
    same transaction and with this account's id, exactly when a split or
    bonus rescales this account's position, so it says both *whether*
    this account was rescaled and *when* (the ``corporate_actions``
    table itself has no account column). The factor is the recorded
    ``new_qty / old_qty``; if those are missing it is derived from the
    ratio (``num/den`` for a split, ``(num + den)/den`` for a bonus).
    Rights issues do not rescale existing shares and are ignored.

    ``trade_mark`` is the payload's ``last_trade_rowid``: the highest
    ``trades`` rowid of the account when the action was applied, so the
    trades it rescaled are exactly those at or below it. Events written
    before the mark was recorded have none (``None``).

    Only events after the account's last ``account_reset`` (by event
    rowid, never by timestamp) count: a reset wipes the trades and the
    position those actions rescaled, and a re-run on an earlier clock
    must not see them. The payload symbol is compared normalized, so an
    event stored before symbols were normalized still matches.
    """
    rows = conn.execute(
        "SELECT rowid AS rid, payload, recorded_at FROM events "
        "WHERE account_id = ? AND event_type = 'corporate_action' "
        "AND rowid > COALESCE((SELECT MAX(rowid) FROM events "
        "WHERE account_id = ? AND event_type = 'account_reset'), 0) "
        "ORDER BY rowid",
        (ctx.account_id, ctx.account_id),
    ).fetchall()
    out: list[tuple[str, int, str, float, int | None]] = []
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(p, dict):
            continue
        kind = p.get("type")
        sym = p.get("symbol")
        if kind not in ("split", "bonus") or not isinstance(sym, str):
            continue
        sym = normalize_symbol(sym)
        if not sym or (symbol is not None and sym != symbol):
            continue
        factor = _ratio_factor(kind, p)
        if factor is None:
            continue
        mark = p.get("last_trade_rowid")
        if not isinstance(mark, int) or isinstance(mark, bool):
            mark = None
        out.append((r["recorded_at"], r["rid"], sym, factor, mark))
    return out


def _ratio_factor(kind: str, payload: dict) -> float | None:
    """Quantity multiplier of one split or bonus event (see above)."""
    old, new = payload.get("old_qty"), payload.get("new_qty")
    try:
        if old is not None and new is not None and float(old) > 0:
            return float(new) / float(old)
        num, den = float(payload["ratio_num"]), float(payload["ratio_den"])
    except (KeyError, TypeError, ValueError):
        return None
    if num <= 0 or den <= 0:
        return None
    return num / den if kind == "split" else (num + den) / den


def _intraday_lots(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None = None,
) -> dict[str, list[list]]:
    """Open intraday lots per symbol, oldest first, as ``[session, qty]``.

    :func:`_replay_intraday_lots`, memoised in memory on the broker
    context (``ctx.intraday_lots_memo``, so per broker object: another
    broker on the same database keeps its own memo and never trusts
    this one). The watcher reads the account-wide lots on every tick,
    and nearly always nothing they depend on has changed since.

    Key (:func:`_intraday_lots_key`, read on ``conn`` before the
    replay): database path, account id, ``symbol`` filter, settlement
    mode, the account's highest ``trades`` rowid, and its highest
    ``events`` rowid among ``corporate_action`` and ``account_reset``.
    Within one reset epoch the account's trades are only ever added,
    each with a higher rowid; a split or bonus applied to the account,
    and a reset (which deletes the trades, whose rowids may then be
    reused), each add an event. So an unchanged key means an unchanged
    replay. The lots carry the session of their own trade, not the
    current one, so the key needs no session date: the carried-over
    filter is applied by the callers after this.

    Inside a write transaction (``conn.in_transaction``) the memo is
    bypassed both ways: the replay runs on ``conn`` and sees what the
    transaction already wrote, and nothing is stored, since a rolled
    back trade frees its rowid for a different trade. ``reset()``
    needs no hook: its ``account_reset`` event moves the key.

    Returns a copy; changing it never changes the memo.
    """
    if conn.in_transaction:
        return _replay_intraday_lots(ctx, conn, symbol)
    key = _intraday_lots_key(ctx, conn, symbol)
    hit = ctx.intraday_lots_memo.get(symbol)
    if hit is not None and hit[0] == key:
        return _copy_lots(hit[1])
    lots = _replay_intraday_lots(ctx, conn, symbol)
    # One assignment: the watcher thread shares this context.
    ctx.intraday_lots_memo[symbol] = (key, _copy_lots(lots))
    return lots


def _intraday_lots_key(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None,
) -> tuple:
    """The memo key of :func:`_intraday_lots`, read on ``conn``.

    Both reads are index searches: trades through the covering
    ``(account_id, executed_at)`` index; events through the
    ``(event_type, recorded_at)`` index (the unary ``+`` keeps the
    planner off the account index, which would visit every event of
    the account instead of only the corporate-action and reset ones).
    """
    row = conn.execute(
        "SELECT (SELECT MAX(rowid) FROM trades WHERE account_id = ?), "
        "(SELECT MAX(rowid) FROM events WHERE +account_id = ? "
        "AND event_type IN ('corporate_action', 'account_reset'))",
        (ctx.account_id, ctx.account_id),
    ).fetchone()
    return (ctx.persistence.db_path, ctx.account_id, symbol,
            ctx.settlement.mode, row[0], row[1])


def _copy_lots(lots: dict[str, list[list]]) -> dict[str, list[list]]:
    """A copy of ``lots`` sharing no mutable list with it."""
    return {sym: [list(lot) for lot in sym_lots]
            for sym, sym_lots in lots.items()}


def _replay_intraday_lots(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None = None,
) -> dict[str, list[list]]:
    """Open intraday lots per symbol, oldest first, as ``[session, qty]``.

    The uncached replay behind :func:`_intraday_lots`. Replays
    ``trades`` and this account's splits and bonuses
    (:func:`_share_ratio_actions`) together in time order. An INTRADAY
    buy opens a lot tagged with the trading session it executed in
    (:meth:`NSECalendar.session_date_for`); a sale that counts closes
    open lots oldest first, and only lots bought before it, so an
    intraday sale of delivery shares on one day cannot cancel intraday
    shares bought on a later day. A split or bonus multiplies every
    open lot of its symbol by the factor it applied to the position, so
    a forward split does not leave the new shares looking deliverable
    and a reverse split does not leave phantom intraday shares that a
    square-off would take out of a delivery position.

    Which sales count: INTRADAY sales always. In T+1 mode a DELIVERY
    sale never does, because it may not draw on intraday shares
    (:func:`sellable_qty`). In T+0 mode every product draws on one pool,
    so any sale counts and takes intraday shares first; otherwise shares
    already gone would remain "intraday" and a later square-off would
    sell a delivery position. ``symbol`` limits the replay to one symbol.

    What is read: only the trades that can open or close a lot, so in
    T+1 mode only INTRADAY trades, and in T+0 mode INTRADAY buys plus
    every sale. An account (or symbol) with no INTRADAY buy has no lots
    and is answered without reading the rest of its history.

    Ordering: trades by ``executed_at`` (then rowid). A split or bonus
    that recorded the account's last trade rowid when it was applied
    (``trade_mark``, see :func:`_share_ratio_actions`) is decided by
    commit order, never by where timestamps put it: every trade of its
    symbol at or below the mark (committed before the action) has its
    quantity, buy or sell, multiplied by the action's factor exactly
    once, and no trade above the mark is touched. So every quantity in
    the replay is in post-action shares, and a lot opened before the
    action is scaled once wherever its timestamp places it: a split and
    a trade stamped with one identical instant (a frozen replay clock),
    or a later trade stamped earlier (a replay clock rewound without a
    reset), still count as they happened. Sales keep closing open lots
    oldest first by timestamp. An older action without a mark is placed
    by when it was applied, after every trade with the same timestamp,
    and rescales every open lot of its symbol.
    """
    t_plus_1 = ctx.settlement.mode == SettlementMode.T_PLUS_1
    intraday_value = ProductType.INTRADAY.value
    buy_value = OrderSide.BUY.value
    # No INTRADAY buy order on the account, no lot: answered from
    # ``orders`` alone (through its ``(account_id, product_type)``
    # index), without joining the trade history. (Not for one symbol:
    # ``orders`` has no symbol index, and the symbol-filtered trade
    # query below, on ``trades(account_id, symbol, executed_at)``, is the
    # cheaper read.)
    if symbol is None and conn.execute(
        "SELECT 1 FROM orders WHERE account_id = ? AND product_type = ? "
        "AND side = ? LIMIT 1",
        (ctx.account_id, intraday_value, buy_value),
    ).fetchone() is None:
        return {}

    base = (
        "FROM trades t JOIN orders o "
        "ON o.id = t.order_id AND o.account_id = t.account_id "
        "WHERE t.account_id = ?"
    )
    params: list = [ctx.account_id]
    if symbol is not None:
        base += " AND t.symbol = ?"
        params.append(symbol)
    if t_plus_1:
        relevant = " AND o.product_type = ?"
        relevant_params = [intraday_value]
    else:
        relevant = " AND (o.product_type = ? OR t.side = ?)"
        relevant_params = [intraday_value, OrderSide.SELL.value]
    rows = conn.execute(
        "SELECT t.rowid AS rid, t.symbol AS symbol, t.side AS side, "
        "t.qty AS qty, t.executed_at AS executed_at, "
        f"o.product_type AS product_type {base}{relevant} "
        "ORDER BY t.executed_at, t.rowid",
        [*params, *relevant_params],
    ).fetchall()
    if not any(r["side"] == buy_value and r["product_type"] == intraday_value
               for r in rows):
        return {}

    actions = _share_ratio_actions(ctx, conn, symbol)
    marked: dict[str, list[tuple[int, float]]] = {}
    for _applied_at, _rid, sym, factor, mark in actions:
        if mark is not None:
            marked.setdefault(sym, []).append((mark, factor))
    schedule = _schedule_ratio_actions(
        rows, [a for a in actions if a[4] is None],
    )

    # A lot is [executed_at, qty]; the session is worked out at the
    # end, only for lots still open.
    lots: dict[str, list[list]] = {}
    for i, r in enumerate(rows):
        for action in schedule.get(i, ()):
            _rescale_lots(lots, *action)
        sym = r["symbol"]
        intraday = r["product_type"] == intraday_value
        qty = float(r["qty"]) * _committed_factor(marked.get(sym), r["rid"])
        if r["side"] == buy_value:
            if intraday:
                lots.setdefault(sym, []).append([r["executed_at"], qty])
        elif intraday or not t_plus_1:
            _close_oldest(lots.get(sym, []), qty)
    for action in schedule.get(len(rows), ()):
        _rescale_lots(lots, *action)

    sessions: dict[str, date] = {}
    out: dict[str, list[list]] = {}
    for sym, sym_lots in lots.items():
        for executed_at, qty in sym_lots:
            session = sessions.get(executed_at)
            if session is None:
                session = ctx.calendar.session_date_for(
                    datetime.fromisoformat(executed_at),
                )
                sessions[executed_at] = session
            out.setdefault(sym, []).append([session, qty])
    return out


def _committed_factor(
    marked: list[tuple[int, float]] | None,
    rowid: int,
) -> float:
    """Product of the factors of the marked splits and bonuses committed
    after trade ``rowid`` (``marked``: one symbol's ``(trade_mark,
    factor)`` pairs; a mark at or above the rowid means the trade came
    first and the action rescaled it)."""
    factor = 1.0
    for mark, f in marked or ():
        if rowid <= mark:
            factor *= f
    return factor


def _schedule_ratio_actions(
    rows: list[sqlite3.Row],
    actions: list[tuple[str, int, str, float, int | None]],
) -> dict[int, list[tuple[str, float]]]:
    """Where each split or bonus WITHOUT a trade mark goes in the replay
    of ``rows``.

    Maps a row index to the actions replayed just before that row
    (``len(rows)``: after the last one), each as ``(symbol, factor)``,
    in the order they were written: after every trade whose timestamp is
    at or before the action's. Marked actions are not scheduled; they
    are applied to the trades they rescaled (:func:`_committed_factor`).
    """
    if not actions:
        return {}
    times = [r["executed_at"] for r in rows]
    schedule: dict[int, list[tuple[str, float]]] = {}
    for applied_at, _rid, sym, factor, _mark in actions:
        index = bisect.bisect_right(times, applied_at)
        schedule.setdefault(index, []).append((sym, factor))
    return schedule


def _rescale_lots(
    lots: dict[str, list[list]],
    symbol: str,
    factor: float,
) -> None:
    """Multiply every open lot of ``symbol`` by ``factor``."""
    for lot in lots.get(symbol, ()):
        lot[1] *= factor


def _close_oldest(lots: list[list], qty: float) -> None:
    """Take ``qty`` off ``lots`` oldest first (floored at nothing left)."""
    while qty > _QTY_EPSILON and lots:
        take = min(qty, lots[0][1])
        lots[0][1] -= take
        qty -= take
        if lots[0][1] <= _QTY_EPSILON:
            lots.pop(0)


def _intraday_balances(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None = None,
) -> dict[str, float]:
    """Open intraday shares per symbol (the sum of :func:`_intraday_lots`)."""
    totals = {
        sym: sum(q for _, q in sym_lots)
        for sym, sym_lots in _intraday_lots(ctx, conn, symbol).items()
    }
    return {s: q for s, q in totals.items() if q > _QTY_EPSILON}


def _carried_over_balances(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str | None = None,
) -> dict[str, float]:
    """Open intraday shares bought in a session before the current one.

    The current session is :meth:`NSECalendar.session_date_for` of the
    broker clock's now (today, during the REGULAR phase). These are
    shares an earlier square-off missed or had refused.
    """
    current = ctx.calendar.session_date_for(ctx.clock.now())
    totals = {
        sym: sum(q for session, q in sym_lots if session < current)
        for sym, sym_lots in _intraday_lots(ctx, conn, symbol).items()
    }
    return {s: q for s, q in totals.items() if q > _QTY_EPSILON}


def open_intraday_exposure(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
) -> dict[str, float]:
    """Intraday shares still open per symbol, as the square-off sees them.

    Computed from what actually filled (:func:`_intraday_balances` over
    ``trades``), whatever each order's final status and whatever day it
    was placed, so a cancelled or rejected partial order's shares and
    shares left over from an interrupted pass are all found. Each figure
    is capped at what an INTRADAY sell may take now
    (:func:`sellable_qty`), so shares that are already gone are never
    chased.
    """
    out: dict[str, float] = {}
    for sym, balance in sorted(_intraday_balances(ctx, conn).items()):
        qty = min(balance,
                  sellable_qty(ctx, conn, sym, ProductType.INTRADAY))
        if qty > _QTY_EPSILON:
            out[sym] = qty
    return out


def square_off_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
) -> float:
    """One symbol's figure from :func:`open_intraday_exposure` (0.0 if none).

    What the square-off may sell of ``symbol`` right now: its open
    intraday balance capped at what an INTRADAY sell may take. Read it
    inside the write transaction that applies the sale so the figure
    cannot go stale before the sale commits.
    """
    qty = min(intraday_open_qty(ctx, conn, symbol),
              sellable_qty(ctx, conn, symbol, ProductType.INTRADAY))
    return qty if qty > _QTY_EPSILON else 0.0


def carried_over_intraday_exposure(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
) -> dict[str, float]:
    """Intraday shares left open from an earlier session, per symbol.

    Like :func:`open_intraday_exposure`, but only the lots bought in a
    session before the current one (:func:`_carried_over_balances`),
    capped at what an INTRADAY sell may take now.
    """
    out: dict[str, float] = {}
    for sym, balance in sorted(_carried_over_balances(ctx, conn).items()):
        qty = min(balance,
                  sellable_qty(ctx, conn, sym, ProductType.INTRADAY))
        if qty > _QTY_EPSILON:
            out[sym] = qty
    return out


def carried_over_square_off_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
) -> float:
    """One symbol's figure from :func:`carried_over_intraday_exposure`.

    Read inside the sale's write transaction, so a pass that only closes
    shares carried over from an earlier session can never sell shares
    bought today, however the balance moved since it was read.
    """
    carried = _carried_over_balances(ctx, conn, symbol).get(symbol, 0.0)
    qty = min(carried, sellable_qty(ctx, conn, symbol, ProductType.INTRADAY))
    return qty if qty > _QTY_EPSILON else 0.0


def cancel_intraday_bracket_legs(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
) -> int:
    """Cancel ``symbol``'s open INTRADAY bracket exit legs. Returns the count.

    Called in the square-off's write transaction once no intraday shares
    of ``symbol`` remain open. Takes open (PENDING or PARTIALLY_FILLED)
    INTRADAY SELL orders with a parent whose parent has FILLED: those
    are live legs waiting to close shares that are gone. Children of a
    parent that has not filled are dormant and are left alone, because
    that parent may still fill (a GTT entry in a later session) and then
    needs its exits. Each cancelled leg gets ``cancelled_at``, a
    ``rejection_reason`` and its own ``order_cancelled`` event.
    """
    open_statuses = (OrderStatus.PENDING.value,
                     OrderStatus.PARTIALLY_FILLED.value)
    rows = conn.execute(
        "SELECT c.id AS id, c.parent_order_id AS parent FROM orders c "
        "JOIN orders p ON p.id = c.parent_order_id "
        "AND p.account_id = c.account_id "
        "WHERE c.account_id = ? AND c.symbol = ? AND c.side = ? "
        "AND c.product_type = ? AND c.status IN (?, ?) AND p.status = ?",
        (ctx.account_id, symbol, OrderSide.SELL.value,
         ProductType.INTRADAY.value, *open_statuses,
         OrderStatus.FILLED.value),
    ).fetchall()
    now = ctx.now_iso()
    n = 0
    for r in rows:
        cur = conn.execute(
            "UPDATE orders SET status = ?, cancelled_at = ?, "
            "rejection_reason = 'intraday square-off closed the position' "
            "WHERE id = ? AND account_id = ? AND status IN (?, ?)",
            (OrderStatus.CANCELLED.value, now, r["id"], ctx.account_id,
             *open_statuses),
        )
        if cur.rowcount == 1:
            ctx.emit(conn, event_type="order_cancelled", order_id=r["id"],
                     payload={"reason": "intraday_square_off",
                              "symbol": symbol, "parent": r["parent"]})
            n += 1
    if n:
        logger.info("Square-off cancelled %d open intraday bracket leg(s) "
                    "of %s", n, symbol)
    return n


def intraday_entry_closed(
    ctx: BrokerContext,
    side: OrderSide,
    product_type: ProductType,
) -> bool:
    """True when ``side``/``product_type`` would open intraday exposure
    after the running session's square-off cutoff.

    Only INTRADAY buys open exposure (long-only cash equities), so sells
    and DELIVERY orders are never blocked. The window is the rest of the
    REGULAR session from the cutoff (``SettlementConfig``
    ``auto_square_off_at``, default 15:15 IST) to the 15:30 close; an
    order placed after the close belongs to the next session and may
    queue. Applies only with ``enforce_market_hours`` on, like every
    other session rule: a manually driven broker has no session.
    """
    if not ctx.enforce_market_hours:
        return False
    if side != OrderSide.BUY or product_type != ProductType.INTRADAY:
        return False
    now = ctx.clock.now()
    return (
        ctx.settlement.is_square_off_time(now)
        and ctx.calendar.is_market_open(now)
    )


def require_intraday_entry_open(
    ctx: BrokerContext,
    symbol: str,
    side: OrderSide,
    product_type: ProductType,
) -> None:
    """Raise :class:`IntradayCutoffError` when :func:`intraday_entry_closed`.

    Called at submission and before every fill or stop trigger, ahead of
    any write.
    """
    if intraday_entry_closed(ctx, side, product_type):
        cutoff = ctx.settlement.config.auto_square_off_at
        raise IntradayCutoffError(
            f"Refusing INTRADAY BUY of {symbol}: new intraday exposure is "
            f"not allowed after the {cutoff:%H:%M} square-off cutoff. "
            f"Intraday sells are still accepted; use "
            f"product_type=ProductType.DELIVERY to buy for delivery.",
        )


def sellable_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
    product_type: ProductType,
) -> float:
    """Shares of ``symbol`` a ``product_type`` sell may take right now.

    T+1 mode (one ``positions`` row holds both products, so the split is
    derived):

    - Unsettled DELIVERY buys are sellable by no product: they are not
      in the demat yet, and an INTRADAY sell borrowing them would be a
      naked short in disguise.
    - DELIVERY additionally excludes today's open INTRADAY shares,
      which are squared off, never delivered.

    T+0 (legacy) mode treats the whole position as fungible.
    """
    held = symbol_position_qty(ctx, conn, symbol)
    if ctx.settlement.mode != SettlementMode.T_PLUS_1:
        return held
    unsettled = ctx.settlement.unsettled_buy_qty(
        conn, account_id=ctx.account_id, symbol=symbol,
        as_of=ctx.clock.now().date(),
    )
    free = held - unsettled
    if product_type == ProductType.DELIVERY:
        free -= intraday_open_qty(ctx, conn, symbol)
    return max(0.0, free)


def _require_sellable(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    symbol: str,
    qty: float,
    product_type: ProductType,
) -> None:
    available = sellable_qty(ctx, conn, symbol, product_type)
    if qty > available + _QTY_EPSILON:
        held = symbol_position_qty(ctx, conn, symbol)
        raise InsufficientSharesError(
            f"Only {available:g} share(s) of {symbol} are deliverable / "
            f"sellable today as {product_type.value} (held={held:g}; "
            f"unsettled T+1 delivery buys and today's intraday shares "
            f"are not available to every product). Use "
            f"product_type=ProductType.INTRADAY for same-day round-trips, "
            f"or wait for settlement.",
        )


def risk_context(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    side: OrderSide,
    symbol: str,
    qty: float,
    price: float,
) -> RiskContext:
    """Build a :class:`RiskContext` from the position and cash on ``conn``.

    Equity is approximated as cash plus this symbol's position at cost,
    the same figure the submission-time check has always used.
    """
    row = conn.execute(
        "SELECT qty, avg_cost FROM positions "
        "WHERE account_id = ? AND symbol = ?",
        (ctx.account_id, symbol),
    ).fetchone()
    existing_qty = row["qty"] if row is not None else 0.0
    existing_avg = row["avg_cost"] if row is not None else 0.0
    cash_row = conn.execute(
        "SELECT cash FROM account WHERE account_id = ?",
        (ctx.account_id,),
    ).fetchone()
    cash = cash_row["cash"] if cash_row else 0.0
    return RiskContext(
        side=side, symbol=symbol, qty=qty, price=price,
        existing_qty=existing_qty, existing_avg_cost=existing_avg,
        equity=cash + existing_qty * existing_avg,
    )


# Failures that end a queued order at fill time instead of retrying it
# on every tick: the state that made the fill invalid will not fix itself
# within the order's life in any way the simulator can predict.
FILL_REVALIDATION_ERRORS = (
    RiskViolation, InsufficientFundsError, InsufficientSharesError,
)


def revalidate_fill(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    side: OrderSide,
    symbol: str,
    qty: float,
    price: float,
    fees: float,
    product_type: ProductType,
    *,
    order: Order | None = None,
) -> None:
    """Re-check a fill against the state on ``conn`` before applying it.

    Call inside the fill's write transaction, before any write. ``qty``
    is the slice being filled now. Raises one of
    :data:`FILL_REVALIDATION_ERRORS`.

    Buys: the per-order notional cap and the position caps
    (:meth:`RiskEngine.check_fill`) at this fill price, and cash
    including fees. With ``order`` (the order row read in this
    transaction) the notional is the whole order's: slices already
    filled at their average price plus everything still unfilled at
    this price, so partial slices are judged on the order's total.

    Sells: per-product sellable inventory. An INTRADAY bracket exit leg
    (``order`` has a parent) is also capped at what its own bracket
    still holds, never more than the symbol's open intraday balance
    (:func:`bracket_leg_open_qty`), because it exists to close its own
    bracket's intraday shares: it may not sell another bracket's or
    another intraday order's shares, and once its bracket's shares are
    gone (sold by the square-off or by hand) it may not sell settled
    delivery shares that :func:`sellable_qty` would otherwise let an
    INTRADAY sell take. A plain INTRADAY sell keeps that freedom. The
    fill paths first shrink such a leg's slice to that cap
    (:func:`bracket_exit_fill_qty`), so this refuses it only when the
    cap is zero.
    """
    if side == OrderSide.BUY:
        order_notional = None
        if order is not None:
            order_notional = (
                order.filled_qty * (order.filled_avg_price or 0.0)
                + (order.qty - order.filled_qty) * price
            )
        ctx.risk_engine.check_fill(
            risk_context(ctx, conn, side, symbol, qty, price),
            order_notional=order_notional,
        )
        cash = conn.execute(
            "SELECT cash FROM account WHERE account_id = ?",
            (ctx.account_id,),
        ).fetchone()["cash"]
        cost = qty * price + fees
        if cost > cash:
            raise InsufficientFundsError(
                f"Need ₹{cost:,.2f} (incl fees ₹{fees:.2f}), have ₹{cash:,.2f}"
            )
    else:
        _require_sellable(ctx, conn, symbol, qty, product_type)
        if (
            order is not None
            and order.parent_order_id is not None
            and product_type == ProductType.INTRADAY
        ):
            _require_open_intraday(ctx, conn, order, qty)


def bracket_leg_open_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
) -> float:
    """What an INTRADAY bracket exit leg may still sell, in total.

    Its own bracket's remaining shares: the parent's filled quantity
    minus what the bracket's exit legs (this leg and its sibling) have
    already sold, capped at the symbol's open intraday balance
    (:func:`intraday_open_qty`), which already reflects any intraday
    shares of the symbol sold by hand or by the square-off. Two intraday
    brackets on one symbol, or a bracket and a separate intraday buy,
    share that balance; this keeps one bracket's leg off the other's
    shares. If the parent row cannot be read, only the symbol's balance
    applies. Read inside the fill's write transaction.
    """
    open_qty = intraday_open_qty(ctx, conn, order.symbol)
    parent = conn.execute(
        "SELECT filled_qty FROM orders WHERE id = ? AND account_id = ?",
        (order.parent_order_id, ctx.account_id),
    ).fetchone()
    if parent is None:
        return open_qty
    sold = conn.execute(
        "SELECT COALESCE(SUM(filled_qty), 0) AS sold FROM orders "
        "WHERE account_id = ? AND parent_order_id = ?",
        (ctx.account_id, order.parent_order_id),
    ).fetchone()["sold"]
    own = max(0.0, float(parent["filled_qty"] or 0.0) - float(sold))
    return min(own, open_qty)


def bracket_exit_fill_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    qty: float,
) -> float:
    """How much of ``qty`` an INTRADAY bracket exit leg may fill now.

    A bracket exit leg (an INTRADAY sell with a parent) exists to close
    its own bracket's intraday shares. When some of them were already
    sold (by hand, say), or the symbol's open intraday shares are fewer
    than the leg asks for, it fills what it may still sell
    (:func:`bracket_leg_open_qty`: its bracket's remaining shares,
    never more than the symbol's open intraday balance) instead of being
    refused, so the remaining shares stay protected and another
    bracket's shares are never taken. Returns ``qty`` unchanged for any
    other order, when ``qty`` fits, or when that cap is zero (the fill
    is then refused by :func:`revalidate_fill`, since the leg may never
    sell delivery shares or another bracket's). Call inside the fill's
    write transaction with the order row read there.

    DELIVERY bracket legs are not capped here: they are held only by
    :func:`sellable_qty` like any DELIVERY sell (settled shares not
    needed elsewhere). Their quantity always equals what their own
    bracket still holds, because legs wake only once the parent has
    FILLED and a leg's partial fill shrinks its sibling, but delivery
    shares are one fungible holding, so if the bracket's shares were
    sold by hand a delivery leg can still sell other settled shares of
    the symbol.

    A caller that gets back less than ``qty`` fills that amount as the
    order's final slice and rewrites the order's ``qty`` to its filled
    quantity, so the order row, the trade and the position agree; the
    sibling leg is then shrunk and cancelled by the usual OCO handling.
    """
    if (
        order.parent_order_id is None
        or order.side != OrderSide.SELL
        or order.product_type != ProductType.INTRADAY
    ):
        return qty
    cap = bracket_leg_open_qty(ctx, conn, order)
    if cap <= _QTY_EPSILON or qty <= cap + _QTY_EPSILON:
        return qty
    return cap


def _require_open_intraday(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    qty: float,
) -> None:
    """Refuse a bracket exit leg larger than :func:`bracket_leg_open_qty`."""
    cap = bracket_leg_open_qty(ctx, conn, order)
    if qty > cap + _QTY_EPSILON:
        raise InsufficientSharesError(
            f"Bracket exit leg wants to sell {qty:g} {order.symbol} but "
            f"its bracket has only {cap:g} intraday share(s) still open; "
            f"it may not sell delivery shares or another order's intraday "
            f"shares. The bracket position was already closed (square-off "
            f"or a manual sell).",
        )


def reject_at_fill(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    error: Exception,
) -> None:
    """Move an open order to a terminal state after failed revalidation.

    Writes in the caller's transaction (commit it, do not raise inside
    it, or the rejection rolls back with everything else):

    - ``REJECTED`` when nothing has filled, ``CANCELLED`` (with
      ``cancelled_at``) when earlier slices did, matching how a user
      cancel of a partially filled order looks; either way
      ``rejection_reason`` records the failure.
    - A bracket parent's still-open children are cancelled too, or they
      would wait forever for a parent that will never fill.
    - Emits ``order_rejected`` with ``stage="fill"``.
    """
    reason = f"{type(error).__name__}: {error}"
    now = ctx.now_iso()
    if order.filled_qty > _QTY_EPSILON:
        conn.execute(
            "UPDATE orders SET status = ?, cancelled_at = ?, "
            "rejection_reason = ? WHERE id = ? AND account_id = ?",
            (OrderStatus.CANCELLED.value, now, reason,
             order.id, ctx.account_id),
        )
    else:
        conn.execute(
            "UPDATE orders SET status = ?, rejection_reason = ? "
            "WHERE id = ? AND account_id = ?",
            (OrderStatus.REJECTED.value, reason, order.id, ctx.account_id),
        )
    children = conn.execute(
        "UPDATE orders SET status = ?, cancelled_at = ?, "
        "rejection_reason = 'parent rejected' "
        "WHERE account_id = ? AND parent_order_id = ? AND status IN (?, ?)",
        (
            OrderStatus.CANCELLED.value, now, ctx.account_id, order.id,
            OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value,
        ),
    ).rowcount
    payload: dict = {
        "symbol": order.symbol, "side": order.side.value, "qty": order.qty,
        "filled_qty": order.filled_qty, "stage": "fill",
        "reason": type(error).__name__, "detail": str(error),
    }
    if children:
        payload["children_cancelled"] = children
    ctx.emit(conn, event_type="order_rejected", order_id=order.id,
             payload=payload)
    logger.warning("REJECT at fill %s %s %s: %s", order.id,
                   order.side.value.upper(), order.symbol, reason)


# ── Order lifecycle transitions ───────────────────────────────────────


def _release_queues(ctx: BrokerContext, symbols: Iterable[str]) -> None:
    """Drop the book-queue levels of ``symbols`` that no open limit
    rests at any more; call after the commit that ended an order (see
    :func:`orders.book_helpers.release_limit_queues`)."""
    from .book_helpers import release_limit_queues  # noqa: PLC0415

    release_limit_queues(ctx, symbols)


def cancel(ctx: BrokerContext, order_id: str) -> bool:
    """Cancel a pending or partially-filled order. Race-safe.

    Bracket-aware: if the cancelled order has children (bracket parent),
    the children are cancelled in the same transaction. If the cancelled
    order *is* a child, we leave the sibling alone — only OCO-on-fill
    cancels siblings.

    After the commit, the in-memory book queue of a level no open limit
    rests at any more is dropped
    (:func:`orders.book_helpers.release_limit_queues`).
    """
    with ctx.persistence.transaction() as conn:
        cur = conn.execute(
            "UPDATE orders SET status = ?, cancelled_at = ? "
            "WHERE id = ? AND account_id = ? AND status IN (?, ?)",
            (
                OrderStatus.CANCELLED.value,
                ctx.now_iso(),
                order_id,
                ctx.account_id,
                OrderStatus.PENDING.value,
                OrderStatus.PARTIALLY_FILLED.value,
            ),
        )
        cancelled = cur.rowcount == 1
        symbol = None
        if cancelled:
            symbol = conn.execute(
                "SELECT symbol FROM orders WHERE id = ? AND account_id = ?",
                (order_id, ctx.account_id),
            ).fetchone()["symbol"]
            child_cur = conn.execute(
                "UPDATE orders SET status = ?, cancelled_at = ?, "
                "rejection_reason = 'parent cancelled' "
                "WHERE account_id = ? AND parent_order_id = ? "
                "AND status IN (?, ?)",
                (
                    OrderStatus.CANCELLED.value, ctx.now_iso(),
                    ctx.account_id, order_id,
                    OrderStatus.PENDING.value,
                    OrderStatus.PARTIALLY_FILLED.value,
                ),
            )
            ctx.emit(
                conn,
                event_type="order_cancelled",
                order_id=order_id,
                payload=(
                    {"children_cancelled": child_cur.rowcount}
                    if child_cur.rowcount else {}
                ),
            )
    if cancelled:
        ctx.drain_pending_events()
        _release_queues(ctx, (symbol,))
        logger.info("CANCEL order %s", order_id)
    return cancelled


def cancel_all(ctx: BrokerContext) -> int:
    """Cancel every open order on the account. Returns count.

    Open means PENDING or PARTIALLY_FILLED: a partial order's remainder
    is cancelled through :func:`cancel`, which keeps what already filled
    (filled qty, trades, fees, position). A bracket child cancelled
    together with its parent is counted once, under the parent.
    """
    with ctx.persistence.read() as conn:
        rows = conn.execute(
            "SELECT id FROM orders WHERE account_id = ? AND status IN (?, ?) "
            "ORDER BY parent_order_id IS NOT NULL, created_at",
            (ctx.account_id, OrderStatus.PENDING.value,
             OrderStatus.PARTIALLY_FILLED.value),
        ).fetchall()
    return sum(1 for r in rows if cancel(ctx, r["id"]))


def day_order_session_closed(
    ctx: BrokerContext,
    created_at: datetime,
    now: datetime,
) -> bool:
    """True once the session a DAY order belongs to has closed at ``now``.

    The session an order belongs to is decided by its own ``created_at``
    and the calendar (:meth:`NSECalendar.session_date_for`): the trading
    day it was placed on if it was placed at or before that day's 15:30
    close, otherwise (after the close, or on a weekend or holiday) the
    next trading day. The order is done once ``now`` is past that
    session's close.
    """
    cal = ctx.calendar
    close = cal.session_close(cal.session_date_for(created_at))
    now_ist = now.replace(tzinfo=close.tzinfo) if now.tzinfo is None else now
    return now_ist > close


def amo_session_closed(
    ctx: BrokerContext,
    created_at: datetime,
    now: datetime,
) -> bool:
    """True once the session an AMO belongs to has closed at ``now``.

    An AMO belongs to the first regular session that opens after it was
    placed: the day it was placed on if that is a trading day and it was
    placed before that day's 09:15 open (in the pre-open or the early
    morning), otherwise the next trading day. Decided from the order's
    own ``created_at`` and the calendar, like
    :func:`day_order_session_closed`.
    """
    cal = ctx.calendar
    placed = (
        created_at.replace(tzinfo=IST) if created_at.tzinfo is None
        else created_at.astimezone(IST)
    )
    session = placed.date()
    if not (cal.is_trading_day(session) and placed.time() < NSE_OPEN):
        session = cal.next_trading_day(session)
    close = cal.session_close(session)
    now_ist = now.replace(tzinfo=close.tzinfo) if now.tzinfo is None else now
    return now_ist > close


def expire_day_orders(ctx: BrokerContext) -> int:
    """End every open DAY order, and every unfilled AMO entry, whose
    session is over. Returns the count.

    Open means PENDING or PARTIALLY_FILLED. Which orders are over:

    - DAY orders, with ``enforce_market_hours`` on: only orders whose
      own session has closed (:func:`day_order_session_closed`). The
      decision comes from each order's ``created_at`` and the calendar,
      never from a "done today" flag, so calling this on every tick,
      after a watcher restart or after missed ticks neither skips nor
      repeats an expiry, and an order queued for the next session is
      left alone.
    - DAY orders, with ``enforce_market_hours`` off: the broker is
      driven manually and has no session to consult, so every open DAY
      order ends now (the caller decides when the session is over).
    - AMO entries (``time_in_force='AMO'`` orders without a parent:
      AMO orders of any type, AMO bracket parents included): with
      ``enforce_market_hours`` on, once the first regular session after
      the order was placed has closed (:func:`amo_session_closed`), so
      an AMO refused for that whole session does not roll into the next
      one. Same calendar-based decision as for DAY orders, so a restart
      neither skips nor repeats it. With ``enforce_market_hours`` off
      there is no session, and AMOs are left alone. The exit legs of an
      AMO bracket carry the parent's ``time_in_force`` but are never
      expired here: once the parent has filled they are live exits, and
      before that they are cancelled with their parent.

    How an order ends:

    - Nothing filled: ``EXPIRED`` with ``expired_at``.
    - Partly filled: ``CANCELLED`` with ``cancelled_at`` and a
      ``rejection_reason`` saying the remainder expired, the same shape
      as a user cancel of a partial order. Filled qty, average price,
      fees, trades and the position are untouched.
    - Either way an ``order_expired`` event is emitted, and the order's
      still-open bracket children are cancelled (``parent expired``),
      or they would wait forever for a parent that will never fill.

    GTT/GTC orders are never touched. After the commit, the book-queue
    levels the ended orders rested at are dropped when no open limit
    rests there any more (:func:`orders.book_helpers.release_limit_queues`).
    """
    now_dt = ctx.clock.now()
    now = ctx.now_iso()
    open_statuses = (OrderStatus.PENDING.value,
                     OrderStatus.PARTIALLY_FILLED.value)
    ended = 0
    ended_symbols: set[str] = set()
    with ctx.persistence.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE account_id = ? AND status IN (?, ?) "
            "AND (time_in_force = 'DAY' "
            "OR (time_in_force = 'AMO' AND parent_order_id IS NULL)) "
            "ORDER BY parent_order_id IS NOT NULL, created_at",
            (ctx.account_id, *open_statuses),
        ).fetchall()
        for row in rows:
            order = row_to_order(row)
            if order.time_in_force == "AMO":
                if not ctx.enforce_market_hours or not amo_session_closed(
                    ctx, order.created_at, now_dt,
                ):
                    continue
            elif ctx.enforce_market_hours and not day_order_session_closed(
                ctx, order.created_at, now_dt,
            ):
                continue
            if _end_day_order(ctx, conn, order, now):
                ended += 1
                ended_symbols.add(order.symbol)
    ctx.drain_pending_events()
    _release_queues(ctx, ended_symbols)
    if ended:
        logger.info("EXPIRE %d DAY/AMO order(s) on account %s",
                    ended, ctx.account_id)
    return ended


def _end_day_order(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    order: Order,
    now: str,
) -> bool:
    """Expire one open DAY order (see :func:`expire_day_orders`)."""
    open_statuses = (OrderStatus.PENDING.value,
                     OrderStatus.PARTIALLY_FILLED.value)
    partial = order.filled_qty > _QTY_EPSILON
    if partial:
        remaining = order.qty - order.filled_qty
        cur = conn.execute(
            "UPDATE orders SET status = ?, cancelled_at = ?, "
            "rejection_reason = ? "
            "WHERE id = ? AND account_id = ? AND status IN (?, ?)",
            (
                OrderStatus.CANCELLED.value, now,
                f"{order.time_in_force} order expired at session close; "
                f"unfilled remainder "
                f"{remaining:g} of {order.qty:g} cancelled",
                order.id, ctx.account_id, *open_statuses,
            ),
        )
    else:
        cur = conn.execute(
            "UPDATE orders SET status = ?, expired_at = ? "
            "WHERE id = ? AND account_id = ? AND status IN (?, ?)",
            (OrderStatus.EXPIRED.value, now, order.id, ctx.account_id,
             *open_statuses),
        )
    if cur.rowcount != 1:
        return False  # already ended as a child of an earlier parent
    children = conn.execute(
        "UPDATE orders SET status = ?, cancelled_at = ?, "
        "rejection_reason = 'parent expired' "
        "WHERE account_id = ? AND parent_order_id = ? AND status IN (?, ?)",
        (OrderStatus.CANCELLED.value, now, ctx.account_id, order.id,
         *open_statuses),
    ).rowcount
    payload: dict = {}
    if partial:
        payload = {"status": OrderStatus.CANCELLED.value,
                   "filled_qty": order.filled_qty,
                   "remaining_qty": order.qty - order.filled_qty}
    if children:
        payload["children_cancelled"] = children
    ctx.emit(conn, event_type="order_expired", order_id=order.id,
             payload=payload)
    return True


def square_off_intraday(
    ctx: BrokerContext,
    *,
    refusals: dict[str, tuple[str, date]] | None = None,
) -> int:
    """Close all open INTRADAY exposure at market. Returns symbols closed.

    What is open comes from :func:`open_intraday_exposure`: filled
    intraday shares not yet sold, from orders of any status placed on
    any day. Nothing is marked done: a pass that is interrupted, or a
    symbol whose sale is refused, simply shows up again in the next
    call's exposure, so the caller (the watcher, on every tick in the
    square-off window) retries until it is closed.

    Each sale is a market INTRADAY sell priced through the canonical
    market path (one quote snapshot, freshness guards, band, book), so
    fees, ledger and events fire normally
    (:func:`orders.market.square_off_sell`). The exposure read here only
    picks the symbols; the quantity actually sold is recomputed inside
    the sale's write transaction and capped at what is still open, so
    two overlapping passes (the watcher and a manual call) or a user's
    intraday sell committing in between never sell delivery shares. A
    symbol counts as closed only when something was sold. Once a
    symbol's intraday shares are all closed its open INTRADAY bracket
    exit legs are cancelled in the same transaction.

    A refusal by market conditions (band, liquidity, stale or delayed
    quote, no price) is logged as one line without a traceback and the
    symbol is skipped for this pass; any other failure is logged with
    its traceback. Neither stops the other symbols.

    ``refusals``: a memo kept by a caller that retries on every tick
    (the watcher), mapping symbol to the ``(reason, day)`` of the
    refusal already logged. With it, the first refusal of a symbol is a
    WARNING and repeats of the same reason on the same day are DEBUG; a
    new reason or a new day is a WARNING again, and a symbol that is
    closed (or has nothing left open) is forgotten. Without it every
    refusal is a WARNING.
    """
    with ctx.persistence.read() as conn:
        targets = open_intraday_exposure(ctx, conn)
    return _square_off_pass(ctx, targets, refusals=refusals,
                            carried_over_only=False)


def square_off_carried_over(
    ctx: BrokerContext,
    *,
    refusals: dict[str, tuple[str, date]] | None = None,
) -> int:
    """Close intraday exposure left open from an earlier session.

    Intraday shares a missed or refused square-off left open overnight
    must not wait for the next day's cutoff: the watcher calls this on
    every REGULAR tick before the cutoff (with ``enforce_market_hours``
    on and ``SettlementConfig.auto_square_off_enabled`` on; with the
    automatic square-off off it never calls it). Only lots bought in a
    session before the current one are sold
    (:func:`carried_over_intraday_exposure`, recomputed inside each
    sale's transaction); today's intraday shares are left for the
    cutoff pass. Pricing, logging (``refusals``), bracket-leg cleanup
    and the return value are as in :func:`square_off_intraday`.
    """
    with ctx.persistence.read() as conn:
        targets = carried_over_intraday_exposure(ctx, conn)
    return _square_off_pass(ctx, targets, refusals=refusals,
                            carried_over_only=True)


def _square_off_pass(
    ctx: BrokerContext,
    targets: dict[str, float],
    *,
    refusals: dict[str, tuple[str, date]] | None,
    carried_over_only: bool,
) -> int:
    """Sell each target symbol at market; see :func:`square_off_intraday`."""
    from .market import square_off_sell  # noqa: PLC0415

    label = "carried-over intraday" if carried_over_only else "intraday"
    if refusals is not None:
        # A symbol with nothing left to close is forgotten, so a later
        # refusal of it is reported afresh.
        for sym in [s for s in refusals if s not in targets]:
            del refusals[sym]
    n = 0
    for symbol, qty in targets.items():
        try:
            sold = square_off_sell(ctx, symbol, qty,
                                   carried_over_only=carried_over_only)
        except RETRYABLE_FILL_REFUSALS as e:
            _log_square_off_refusal(ctx, refusals, symbol, qty, e)
            continue
        except Exception as e:  # noqa: BLE001 — one symbol must not stop the rest
            logger.exception("Auto-square-off failed for %s: %s", symbol, e)
            continue
        if refusals is not None:
            refusals.pop(symbol, None)
        if sold <= _QTY_EPSILON:
            logger.info("Square-off of %s: nothing left open (closed "
                        "since this pass read its exposure)", symbol)
            continue
        n += 1
        logger.info("AUTO-SQUARE-OFF %s qty=%g (%s)", symbol, sold, label)
    return n


def _log_square_off_refusal(
    ctx: BrokerContext,
    refusals: dict[str, tuple[str, date]] | None,
    symbol: str,
    qty: float,
    error: Exception,
) -> None:
    """WARNING for a new (symbol, reason, day), DEBUG for a repeat."""
    reason = type(error).__name__
    key = (reason, ctx.clock.now().date())
    if refusals is not None and refusals.get(symbol) == key:
        logger.debug("Square-off of %s qty=%g still refused (%s); "
                     "retrying next pass", symbol, qty, reason)
        return
    if refusals is not None:
        refusals[symbol] = key
    logger.warning("Square-off of %s qty=%g refused, retrying next "
                   "pass: %s: %s", symbol, qty, reason, error)


# ── Bracket OCO helpers ───────────────────────────────────────────────


def cancel_bracket_siblings(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    filled_child: Order,
) -> None:
    """One-Cancels-Other: when one bracket child fills, cancel its sibling.

    Both are written in one UPDATE so the OCO is atomic.
    """
    parent = filled_child.parent_order_id
    if parent is None:
        return
    cur = conn.execute(
        "UPDATE orders SET status = ?, cancelled_at = ?, "
        "rejection_reason = 'OCO sibling filled' "
        "WHERE account_id = ? AND parent_order_id = ? AND id != ? "
        "AND status IN (?, ?)",
        (
            OrderStatus.CANCELLED.value, ctx.now_iso(),
            ctx.account_id, parent, filled_child.id,
            OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value,
        ),
    )
    if cur.rowcount:
        ctx.emit(
            conn, event_type="bracket_oco_cancelled",
            order_id=filled_child.id,
            payload={"parent": parent, "siblings_cancelled": cur.rowcount},
        )


def rebalance_bracket_sibling_qty(
    ctx: BrokerContext,
    conn: sqlite3.Connection,
    filling_child: Order,
    filled_qty_so_far: float,
) -> None:
    """Shrink the OCO sibling's outstanding qty to match this child's progress.

    When a bracket child partial-fills, the sibling no longer needs to
    cover the just-closed shares. Total exposure across siblings =
    remaining parent position.
    """
    parent_id = filling_child.parent_order_id
    if parent_id is None:
        return
    parent_row = conn.execute(
        "SELECT filled_qty FROM orders WHERE id = ? AND account_id = ?",
        (parent_id, ctx.account_id),
    ).fetchone()
    if parent_row is None:
        return
    parent_filled = float(parent_row["filled_qty"])
    new_sibling_qty = parent_filled - filled_qty_so_far
    if new_sibling_qty <= 0:
        return
    conn.execute(
        "UPDATE orders SET qty = ? "
        "WHERE account_id = ? AND parent_order_id = ? AND id != ? "
        "AND status IN (?, ?) AND qty > ?",
        (
            new_sibling_qty,
            ctx.account_id, parent_id, filling_child.id,
            OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value,
            new_sibling_qty,
        ),
    )


__all__ = [
    "record",
    "record_trade",
    "row_to_order",
    "symbol_position_qty",
    "emit_position_events",
    "apply_buy",
    "apply_sell",
    "intraday_open_qty",
    "square_off_qty",
    "carried_over_intraday_exposure",
    "carried_over_square_off_qty",
    "cancel_intraday_bracket_legs",
    "sellable_qty",
    "risk_context",
    "bracket_leg_open_qty",
    "bracket_exit_fill_qty",
    "FILL_REVALIDATION_ERRORS",
    "revalidate_fill",
    "reject_at_fill",
    "cancel",
    "cancel_all",
    "amo_session_closed",
    "expire_day_orders",
    "square_off_intraday",
    "square_off_carried_over",
    "cancel_bracket_siblings",
    "rebalance_bracket_sibling_qty",
]
