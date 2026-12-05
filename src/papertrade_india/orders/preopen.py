"""Pre-open auction matching.

NSE runs an order-collection auction from 09:00 to 09:08 IST. During
this window:

- Buyers and sellers submit limit orders. No continuous matching.
- At 09:08 the exchange computes a single equilibrium price ("call
  auction" rules).
- Orders that cross at the equilibrium price fill there. Orders that
  don't cross transition to the regular session and queue normally.

Our equilibrium algorithm
-------------------------
We use the same rules NSE publishes:

1. **Maximum executable volume**: pick the price that maximizes the
   total tradeable quantity (min(buy_qty_at_price, sell_qty_at_price)).
2. **Minimum imbalance**: among prices with equal max volume, pick the
   one with the smallest |buy_qty - sell_qty|.
3. **Tie-break by price proximity to last close**: among prices still
   tied, pick the one closest to the previous day's close (which we
   approximate from :attr:`MarketQuote.prev_close` or, failing that,
   the current ``last`` price).
4. **Lexicographic by price** if all else ties — pick the higher price
   so buyers get filled at "their" price.

Why all-or-nothing pro-rata
---------------------------
Real NSE pro-rates allocations among orders at each price level. We
simplify: orders at the equilibrium price (or better) fill *fully* in
order of submission until the matched volume is exhausted. The leftover
orders pass through to the regular session unchanged — they just keep
their queued state.

What this does not model
------------------------
- Iceberg / disclosed-qty orders.
- Indicative price computation that real NSE publishes during the window.
- AON (all-or-none) and FOK (fill-or-kill) flag handling — every order
  is treated as "ordinary limit, partial OK on rollover".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _BookRow:
    """One side of one price level in the auction book."""

    price: float
    qty: float
    order_id: str
    submission_seq: int


@dataclass(frozen=True)
class AuctionMatch:
    """Result of a pre-open auction run.

    Fields
    ------
    equilibrium_price:
        The clearing price (``None`` when no overlap → no fills).
    matched_volume:
        Total quantity matched at the equilibrium price.
    fills:
        ``[(order_id, fill_qty, fill_price)]`` for every order that
        partially or fully filled. From :func:`compute_equilibrium`
        these are the proposed allocations, which the caller applies;
        from :func:`run` they are the fills it actually applied, and
        ``matched_volume`` counts only those.
    """

    equilibrium_price: float | None
    matched_volume: float
    fills: list[tuple[str, float, float]]


def compute_equilibrium(
    buys: list[_BookRow],
    sells: list[_BookRow],
    reference_price: float | None = None,
) -> AuctionMatch:
    """Run the auction over the given two-sided book.

    Parameters
    ----------
    buys, sells:
        The collected limit orders for each side. Caller orders them by
        submission time so we can assign fills first-in-first-out.
    reference_price:
        Used as the price-proximity tie-break (typically previous close
        or current last). ``None`` falls back to the midpoint of best
        bid/ask.

    Returns
    -------
    :class:`AuctionMatch`. ``equilibrium_price`` is ``None`` when no
    crossover exists (no fills happen).
    """
    if not buys or not sells:
        return AuctionMatch(equilibrium_price=None, matched_volume=0.0, fills=[])

    # Quick non-overlap check: highest buy < lowest sell ⇒ no auction match.
    max_buy = max(b.price for b in buys)
    min_sell = min(s.price for s in sells)
    if max_buy < min_sell:
        return AuctionMatch(equilibrium_price=None, matched_volume=0.0, fills=[])

    # Candidate prices: every distinct limit price on either side.
    candidates = sorted({b.price for b in buys} | {s.price for s in sells})

    best: tuple[float, float, float, float] | None = None  # (vol, -imbalance, -|p-ref|, p)
    if reference_price is None:
        # Midpoint of crossing range as a sane reference.
        reference_price = (max_buy + min_sell) / 2.0

    for p in candidates:
        # Buyers willing at price p: every buy with limit >= p.
        buy_vol = sum(b.qty for b in buys if b.price >= p)
        # Sellers willing at price p: every sell with limit <= p.
        sell_vol = sum(s.qty for s in sells if s.price <= p)
        vol = min(buy_vol, sell_vol)
        if vol <= 0:
            continue
        imbalance = abs(buy_vol - sell_vol)
        proximity = abs(p - reference_price)
        # Larger vol wins; smaller imbalance wins on tie; closer to ref
        # wins next; higher price wins last (favors buyers).
        score = (vol, -imbalance, -proximity, p)
        if best is None or score > best:
            best = score

    if best is None:
        return AuctionMatch(equilibrium_price=None, matched_volume=0.0, fills=[])
    matched_volume = best[0]
    equilibrium = best[3]

    # Allocate fills: FIFO across buys whose limit >= equilibrium, and
    # sells whose limit <= equilibrium, bounded by ``matched_volume``.
    fills: list[tuple[str, float, float]] = []
    eligible_buys = sorted(
        (b for b in buys if b.price >= equilibrium),
        key=lambda x: x.submission_seq,
    )
    eligible_sells = sorted(
        (s for s in sells if s.price <= equilibrium),
        key=lambda x: x.submission_seq,
    )

    remaining = matched_volume
    for order in eligible_buys:
        if remaining <= 0:
            break
        take = min(order.qty, remaining)
        fills.append((order.order_id, take, equilibrium))
        remaining -= take

    remaining = matched_volume
    for order in eligible_sells:
        if remaining <= 0:
            break
        take = min(order.qty, remaining)
        fills.append((order.order_id, take, equilibrium))
        remaining -= take

    return AuctionMatch(
        equilibrium_price=equilibrium,
        matched_volume=matched_volume,
        fills=fills,
    )


def run(ctx: BrokerContext) -> AuctionMatch:  # type: ignore[name-defined]
    """Match all PENDING limit orders for this account at the equilibrium price.

    Called by the watcher at the PRE_OPEN → REGULAR transition (or
    manually for tests). Implements NSE's call-auction rules: max
    executable volume → min imbalance → closest to reference price →
    higher price.

    Returns the :class:`AuctionMatch`. ``equilibrium_price=None`` when
    no overlap exists (no fills happen).

    Symbol scoping: the auction runs **per symbol**. We loop over every
    symbol with at least one PENDING limit on this account.

    Quotes: one snapshot per symbol supplies the tie-break reference
    price and the previous close for the band check (fetched once for
    the symbol when no snapshot could be taken). The fill price is the
    auction's matched price, taken from the orders' limits, not from a
    quote, so the stale and real-time guards do not apply to it, nor
    does the locked-side check (the matched legs cross each other, not
    the displayed book), nor slippage: buyer and seller both trade at
    the equilibrium price.

    All or nothing per symbol: every leg of one symbol's match is
    applied in ONE write transaction, or none is.

    - Before the transaction, market and clock checks for the whole
      match: the equilibrium price against the daily band (once, it is
      the same for every leg) and each leg's intraday cutoff. A refusal
      leaves every leg of that match pending for the regular session,
      with nothing rejected, and the auction moves on to the next
      symbol.
    - Inside the transaction each leg is re-read and revalidated against
      the account and written (:func:`orders.limit.fill_in_transaction`),
      in the order the match lists them: buys first, then sells, each in
      submission order. Each leg sees what the legs before it wrote, so
      two buys that are affordable one at a time but not together are
      caught, and a sell's proceeds never fund a buy of the same match.
    - If one leg fails that revalidation (funds, notional or position
      cap, shares), everything the match wrote is rolled back, the
      failing order gets its normal fill-time rejection
      (:func:`orders.state.reject_at_fill`, judged on the state left by
      the legs before it), and the other legs stay pending for the
      regular session. If a leg is no longer open (cancelled meanwhile)
      or no longer has the quantity it was matched with (filled in part
      elsewhere), the match is rolled back and nothing is rejected.

    ``matched_volume`` and ``fills`` report only what was applied.
    """
    from ..domain.exceptions import RETRYABLE_FILL_REFUSALS  # noqa: PLC0415
    from ..domain.models import (  # noqa: PLC0415
        OrderSide,
        OrderStatus,
        OrderType,
    )
    from . import state as _state  # noqa: PLC0415
    from .book_helpers import (  # noqa: PLC0415
        fetch_fill_quote,
        release_limit_queues,
        require_price_in_band,
        safe_prev_close,
    )

    with ctx.persistence.read() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE account_id = ? AND status = ? "
            "ORDER BY created_at ASC",
            (ctx.account_id, OrderStatus.PENDING.value),
        ).fetchall()

    all_pending = [
        _state.row_to_order(r) for r in rows
        if OrderType(r["order_type"]) == OrderType.LIMIT
        and r["parent_order_id"] is None
        and r["time_in_force"] in ("DAY", "GTT")
    ]
    if not all_pending:
        return AuctionMatch(equilibrium_price=None, matched_volume=0.0, fills=[])

    by_symbol: dict[str, list] = {}
    for o in all_pending:
        by_symbol.setdefault(o.symbol, []).append(o)

    all_fills: list[tuple[str, float, float]] = []
    total_matched = 0.0
    last_price: float | None = None

    for symbol, orders in by_symbol.items():
        buys = [
            _BookRow(
                price=o.limit_price,  # type: ignore[arg-type]
                qty=o.qty - o.filled_qty,
                order_id=o.id,
                submission_seq=int(o.created_at.timestamp() * 1000),
            )
            for o in orders if o.side == OrderSide.BUY
        ]
        sells = [
            _BookRow(
                price=o.limit_price,  # type: ignore[arg-type]
                qty=o.qty - o.filled_qty,
                order_id=o.id,
                submission_seq=int(o.created_at.timestamp() * 1000),
            )
            for o in orders if o.side == OrderSide.SELL
        ]
        try:
            snapshot = fetch_fill_quote(ctx, symbol)
        except Exception:  # noqa: BLE001 — the reference is only a tie-break
            snapshot = None
        ref_price = snapshot.price if snapshot is not None else None

        match = compute_equilibrium(buys=buys, sells=sells,
                                    reference_price=ref_price)
        if match.equilibrium_price is None:
            continue
        order_of = {o.id: o for o in orders}
        prev_close = (
            snapshot.prev_close if snapshot is not None
            else safe_prev_close(ctx, symbol)
        )
        try:
            require_price_in_band(ctx, symbol, match.equilibrium_price,
                                  prev_close)
            for fill_id, _, _ in match.fills:
                leg = order_of[fill_id]
                _state.require_intraday_entry_open(ctx, symbol, leg.side,
                                                   leg.product_type)
        except RETRYABLE_FILL_REFUSALS as e:
            logger.info("Pre-open auction for %s not applied, its orders "
                        "stay pending: %s: %s", symbol, type(e).__name__, e)
            continue
        applied = _apply_match(ctx, match.fills)
        # Filled or rejected legs no longer rest at their levels.
        release_limit_queues(ctx, (symbol,))
        if not applied:
            continue
        # Each crossed share produces a buy fill AND a sell fill, so
        # summing every fill double counts. Matched volume is one leg.
        filled_by_side = {OrderSide.BUY: 0.0, OrderSide.SELL: 0.0}
        for fill_id, fill_qty, fill_price in applied:
            filled_by_side[order_of[fill_id].side] += fill_qty
            last_price = fill_price
        all_fills.extend(applied)
        total_matched += max(filled_by_side.values())

    return AuctionMatch(
        equilibrium_price=last_price,
        matched_volume=total_matched,
        fills=all_fills,
    )


def _apply_match(
    ctx: BrokerContext,
    fills: list[tuple[str, float, float]],
) -> list[tuple[str, float, float]]:
    """Apply one symbol's matched legs in one transaction, or none.

    Returns the fills written (``[]`` when the match was rolled back).
    See :func:`run` for what happens when a leg fails. Events the
    rolled-back legs queued on ``ctx`` are discarded with them, so
    subscribers never hear of a fill that was not committed.
    """
    from ..domain.exceptions import OrderNoLongerPending  # noqa: PLC0415
    from . import state as _state  # noqa: PLC0415
    from .limit import fill_in_transaction  # noqa: PLC0415

    now = ctx.now_iso()
    applied: list[tuple[str, float, float]] = []
    queued = len(ctx.pending_events)
    try:
        with ctx.persistence.transaction() as conn:
            conn.execute("SAVEPOINT auction_match")
            failing: str | None = None
            try:
                for fill_id, fill_qty, fill_price in fills:
                    failing = fill_id
                    _, slice_qty = fill_in_transaction(
                        ctx, conn, fill_id, fill_price, fill_qty, now,
                    )
                    if abs(slice_qty - fill_qty) > 1e-9:
                        # The leg changed since the match was computed
                        # (filled in part elsewhere): filling what is
                        # left would unbalance the cross.
                        raise OrderNoLongerPending(
                            f"Order {fill_id} changed since the auction "
                            f"matched it; skip",
                        )
                    applied.append((fill_id, slice_qty, fill_price))
            except OrderNoLongerPending:
                _roll_back_match(ctx, conn, queued)
                applied = []
            except _state.FILL_REVALIDATION_ERRORS as e:
                _roll_back_match(ctx, conn, queued)
                applied = []
                row = conn.execute(
                    "SELECT * FROM orders WHERE id = ? AND account_id = ?",
                    (failing, ctx.account_id),
                ).fetchone()
                if row is not None:
                    _state.reject_at_fill(ctx, conn, _state.row_to_order(row),
                                          e)
            conn.execute("RELEASE auction_match")
    except BaseException:
        del ctx.pending_events[queued:]
        raise
    ctx.drain_pending_events()
    for fill_id, slice_qty, fill_price in applied:
        logger.info("AUCTION FILL %s qty=%g @ ₹%.2f", fill_id, slice_qty,
                    fill_price)
    return applied


def _roll_back_match(ctx: BrokerContext, conn, queued: int) -> None:
    """Undo the legs written since the match's savepoint, and drop the
    events they queued."""
    conn.execute("ROLLBACK TO auction_match")
    del ctx.pending_events[queued:]
