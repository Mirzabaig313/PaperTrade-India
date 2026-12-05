"""Order submission pipeline.

:func:`submit_order` is the single entry point for ``buy()`` and
``sell()``. It validates, checks risk and microstructure, enforces
session-phase rules, and dispatches to the right execution module.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..domain.exceptions import (
    AMOWindowClosedError,
    IdempotencyConflict,
    IndiaPaperBrokerError,
    InvalidOrderError,
    MarginNotSupported,
    MarketClosedError,
    RandomBrokerRejection,
)
from ..domain.models import Order, OrderSide, OrderType, ProductType
from ..domain.rules.tick_lot_band import (
    MISSING_LOT_REJECT,
    require_known_lot,
    validate_band,
    validate_lot,
    validate_tick,
)
from ..infrastructure import idempotency as _idempotency
from ..infrastructure.market_hours import SessionPhase
from ..infrastructure.symbols import normalize_symbol
from . import amo as _amo
from . import bracket as _bracket
from . import limit as _limit
from . import market as _market
from . import state as _state
from . import stop as _stop
from .book_helpers import safe_prev_close, symbol_microstructure

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext

logger = logging.getLogger(__name__)

_QTY_EPSILON = 1e-9


def submit_order(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    order_type: OrderType,
    limit_price: float | None,
    time_in_force: str,
    idempotency_key: str | None = None,
    stop_price: float | None = None,
    target_price: float | None = None,
    product_type: ProductType = ProductType.DELIVERY,
) -> Order:
    """Validate, check, and dispatch an order.

    ``symbol`` is normalized with :func:`normalize_symbol` (stripped,
    upper-cased) before anything else, so ``"xyz "`` and ``"XYZ"`` are
    the same order symbol, position and idempotency fingerprint.

    Validation chain (in order):
    1. Basic parameter guards (qty, product_type, price presence)
    2. Latency + rejection simulation
    3. Idempotency replay (fast path; the authoritative check is 9)
    4. Symbol master validation
    5. Microstructure (tick / lot / band on explicit prices; the
       execution price is band-checked again on the fill path). A sell
       of the account's entire holding passes the lot rule even when it
       is not a lot multiple (see :func:`_microstructure_check`)
    6. Risk engine, valuing a buy at the highest price it may be known
       to fill at (see :func:`_submission_risk_price`); buys are checked
       again at their fill price
    7. TIF + session-phase rules (with ``enforce_market_hours``, any
       order that executes at market on submission, a MARKET order or
       a BRACKET without an entry limit, needs the REGULAR phase unless
       it is an AMO, which queues for the next open; and an INTRADAY
       buy of any order type is refused with
       :class:`IntradayCutoffError` between the square-off cutoff and
       the close, see :func:`orders.state.intraday_entry_closed`)
    8. T+1 deliverable-qty check (DELIVERY sells only; same rule as
       :func:`orders.state.sellable_qty`, re-checked at fill time)
    9. Dispatch to execution module. When ``idempotency_key`` is set
       the key is claimed inside the same write transaction that
       inserts the order row, so a concurrent duplicate either replays
       the winner's order or, if its parameters differ, raises
       :class:`IdempotencyConflict`. It never fills twice. A keyed
       request that fails any of steps 4-9 is replayed too if the key
       has meanwhile been committed (the winner may have filled the cap
       or sold the shares the loser's pre-check then saw), so a
       duplicate never gets an error meant for a new order.
    """
    symbol = normalize_symbol(symbol)

    # ── 1. Basic guards ───────────────────────────────────────────────
    if qty <= 0:
        raise InvalidOrderError("qty must be positive")
    if product_type in (ProductType.MARGIN, ProductType.PLEDGE):
        raise MarginNotSupported(
            f"product_type={product_type.value} requires margin / pledge "
            "accounting which the cash-equity simulator does not model. "
            "Use ProductType.DELIVERY (T+1 cash) or "
            "ProductType.INTRADAY (same-day, auto-square-off).",
        )
    if order_type == OrderType.LIMIT and limit_price is None:
        raise InvalidOrderError("limit_price required for LIMIT orders")
    if order_type == OrderType.LIMIT and limit_price is not None and limit_price <= 0:
        raise InvalidOrderError("limit_price must be positive")
    if order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
        if stop_price is None or stop_price <= 0:
            raise InvalidOrderError("stop_price (positive) required for STOP orders")
        if order_type == OrderType.STOP_LIMIT and (
            limit_price is None or limit_price <= 0
        ):
            raise InvalidOrderError("limit_price required for STOP_LIMIT orders")
    if order_type == OrderType.BRACKET:
        if stop_price is None or target_price is None:
            raise InvalidOrderError(
                "BRACKET requires both stop_price and target_price"
            )

    # ── 2. Latency + rejection simulation ────────────────────────────
    if ctx.latency_sim.enabled:
        ctx.latency_sim.sleep()
    if ctx.reject_sim.enabled:
        scenario = ctx.reject_sim.maybe_reject()
        if scenario is not None:
            raise RandomBrokerRejection(
                f"Simulated broker rejection: {scenario.value}"
            )

    # ── 3. Idempotency replay ─────────────────────────────────────────
    request = _idempotency.RequestParams(
        side=side.value, symbol=symbol, qty=qty,
        order_type=order_type.value, limit_price=limit_price,
        time_in_force=time_in_force, product_type=product_type.value,
        stop_price=stop_price, target_price=target_price,
        exchange=ctx.default_exchange.value,
    )
    if idempotency_key is not None:
        replay = _idempotency_replay(ctx, idempotency_key, request)
        if replay is not None:
            return replay

    try:
        return _validate_and_dispatch(
            ctx, symbol, qty, side, order_type, limit_price, time_in_force,
            stop_price, target_price, product_type, idempotency_key, request,
        )
    except IdempotencyConflict:
        raise
    except (_idempotency.KeyAlreadyClaimed, _RiskRejected,
            IndiaPaperBrokerError) as e:
        # With a key, any failure past the fast-path lookup may be a
        # losing duplicate: the winner committed the key and changed
        # the state a pre-check read (cap now full, shares now sold), or
        # took the key inside the dispatch transaction. Its request is
        # ours, so hand back its order (or IdempotencyConflict if the
        # parameters differ) rather than an error meant for a new order.
        if idempotency_key is not None:
            replay = _idempotency_replay(ctx, idempotency_key, request)
            if replay is not None:
                return replay
        if isinstance(e, _idempotency.KeyAlreadyClaimed):
            raise IdempotencyConflict(
                f"Idempotency key {idempotency_key!r} was claimed by a "
                "concurrent request whose order no longer exists "
                "(reset or TTL cleanup). Retry with a fresh key."
            ) from None
        if isinstance(e, _RiskRejected):
            # Emitted only now, so a replayed duplicate leaves no
            # ``order_rejected`` event for an order that did fill.
            _emit_risk_rejection(ctx, symbol, side, qty, e.error)
            raise e.error from None
        raise


def _validate_and_dispatch(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    order_type: OrderType,
    limit_price: float | None,
    time_in_force: str,
    stop_price: float | None,
    target_price: float | None,
    product_type: ProductType,
    idempotency_key: str | None,
    request: _idempotency.RequestParams,
) -> Order:
    """Steps 4-9 of :func:`submit_order`."""
    # ── 4. Symbol master ──────────────────────────────────────────────
    with ctx.persistence.read() as conn:
        ctx.symbol_master.validate(conn, symbol, ctx.default_exchange)

    # ── 5. Microstructure ─────────────────────────────────────────────
    _microstructure_check(ctx, symbol, side, qty, limit_price, stop_price,
                          target_price, product_type)

    # ── 6. Risk ───────────────────────────────────────────────────────
    risk_price = _submission_risk_price(ctx, symbol, side, order_type,
                                        limit_price, stop_price)
    _risk_check(ctx, side, symbol, qty, risk_price)

    # ── 7. TIF + session-phase rules ──────────────────────────────────
    valid_tif = {"DAY", "GTT", "GTC", "AMO", "IOC"}
    if time_in_force not in valid_tif:
        raise InvalidOrderError(
            f"Unsupported time_in_force {time_in_force!r}. "
            f"Valid: {sorted(valid_tif)}"
        )
    if time_in_force == "IOC":
        raise InvalidOrderError(
            "time_in_force='IOC' is reserved and not yet implemented. "
            "Use 'DAY' for normal session orders."
        )

    phase = ctx.calendar.current_phase(ctx.clock.now())
    is_amo = time_in_force == "AMO"

    if is_amo and phase == SessionPhase.REGULAR:
        raise AMOWindowClosedError(
            "AMO orders cannot be submitted during the REGULAR session. "
            "Submit AMOs after market close (POST_CLOSE / CLOSED) so "
            "they queue for the next open. For an in-session order, "
            "use time_in_force='DAY'.",
        )

    _require_market_session(ctx, phase, order_type, limit_price, is_amo)
    _state.require_intraday_entry_open(ctx, symbol, side, product_type)

    # ── 8. T+1 deliverable-qty check ─────────────────────────────────
    # Early, friendly refusal, kept to its historical scope: intraday
    # and T+0 sells are still accepted ahead of their shares. The
    # binding per-product check runs in the fill transaction
    # (revalidate_fill / apply_sell) for every product and mode, so such
    # a sell is rejected terminally at its first crossing if the shares
    # are still not there.
    from ..execution.settlement import SettlementMode  # noqa: PLC0415

    if (
        side == OrderSide.SELL
        and product_type == ProductType.DELIVERY
        and ctx.settlement.mode == SettlementMode.T_PLUS_1
    ):
        _sellable_check(ctx, symbol, qty, product_type)

    # ── 9. Dispatch (idempotency key claimed in the same transaction) ──
    claim = (
        _idempotency.Claim(
            account_id=ctx.account_id, key=idempotency_key,
            request_hash=_idempotency.fingerprint(request),
            created_at=ctx.now_iso(),
        )
        if idempotency_key is not None else None
    )
    return _dispatch(ctx, symbol, qty, side, order_type, limit_price,
                     time_in_force, stop_price, target_price,
                     product_type, is_amo, claim)


def _dispatch(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    order_type: OrderType,
    limit_price: float | None,
    time_in_force: str,
    stop_price: float | None,
    target_price: float | None,
    product_type: ProductType,
    is_amo: bool,
    claim: _idempotency.Claim | None,
) -> Order:
    if order_type == OrderType.MARKET:
        if is_amo:
            return _amo.queue(ctx, symbol, qty, side, time_in_force,
                              product_type, idempotency=claim)
        return _market.execute(ctx, symbol, qty, side, time_in_force,
                               product_type=product_type, idempotency=claim)
    if order_type == OrderType.LIMIT:
        assert limit_price is not None
        return _limit.queue(ctx, symbol, qty, side, limit_price, time_in_force,
                            product_type=product_type, idempotency=claim)
    if order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
        assert stop_price is not None
        return _stop.queue(ctx, symbol, qty, side, order_type, stop_price,
                           limit_price, time_in_force,
                           product_type=product_type, idempotency=claim)
    # BRACKET
    assert stop_price is not None and target_price is not None
    return _bracket.queue(ctx, symbol, qty, side, limit_price, stop_price,
                          target_price, time_in_force,
                          product_type=product_type, idempotency=claim)


# ── Private helpers ───────────────────────────────────────────────────


def _executes_at_market(order_type: OrderType, limit_price: float | None) -> bool:
    """True when submitting the order executes at market immediately:
    a plain MARKET order, or a BRACKET with no entry limit (its MARKET
    parent fills at submission)."""
    return order_type == OrderType.MARKET or (
        order_type == OrderType.BRACKET and limit_price is None
    )


def _require_market_session(
    ctx: BrokerContext,
    phase: SessionPhase,
    order_type: OrderType,
    limit_price: float | None,
    is_amo: bool,
) -> None:
    """The one session rule for every order that executes at market.

    With ``enforce_market_hours`` on, a market execution (see
    :func:`_executes_at_market`) is only accepted in the REGULAR phase.
    AMOs are exempt because they queue for the next open instead of
    executing (a market-entry bracket with ``time_in_force='AMO'`` queues
    its parent the same way); PRE_OPEN accepts limits only.
    """
    if (
        ctx.enforce_market_hours
        and phase != SessionPhase.REGULAR
        and _executes_at_market(order_type, limit_price)
        and not is_amo
    ):
        label = "MARKET" if order_type == OrderType.MARKET else "market-entry BRACKET"
        raise MarketClosedError(
            f"Cannot fill {label} order — current phase: {phase.value}. "
            f"Next REGULAR open: {ctx.calendar.next_open(ctx.clock.now())}. "
            f"Use time_in_force='AMO' to queue for the next session, "
            f"or a LIMIT order during PRE_OPEN.",
        )


def _idempotency_replay(
    ctx: BrokerContext,
    key: str,
    request: _idempotency.RequestParams,
) -> Order | None:
    with ctx.persistence.read() as conn:
        entry = _idempotency.lookup(conn, ctx.account_id, key)
    if entry is None:
        return None

    if not _idempotency.request_matches(entry.request_hash, request):
        raise IdempotencyConflict(
            f"Idempotency key {key!r} was previously used with "
            f"different parameters. Use a fresh key for new requests."
        )

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (entry.order_id, ctx.account_id),
        ).fetchone()
    if row is None:
        logger.warning(
            "Idempotency key %s pointed at missing order %s; replaying as new",
            key, entry.order_id,
        )
        return None
    order = _state.row_to_order(row)
    logger.debug("Idempotency replay: key=%s -> order=%s", key, order.id)
    return order


def _submission_risk_price(
    ctx: BrokerContext,
    symbol: str,
    side: OrderSide,
    order_type: OrderType,
    limit_price: float | None,
    stop_price: float | None,
) -> float:
    """The price the submission risk check values the order at.

    Buys use the highest price the order may be known to fill at:

    - An entry limit (LIMIT, STOP_LIMIT, limit-entry BRACKET) bounds the
      fill, so the limit alone is used. Taking the last price as well
      would refuse a buy limit placed below the market that can never
      breach the cap.
    - STOP_MARKET executes at market once the stop is crossed, so at the
      stop or above: the higher of the stop and the last price.
    - MARKET (including AMO) and market-entry BRACKET: the last price. A
      BRACKET's ``stop_price`` and ``target_price`` are exit prices and
      never value the entry.

    When the last price is needed and unavailable it counts as 0.0, so
    an AMO placed while the feed is down is accepted;
    :meth:`RiskEngine.check_fill` applies the caps again at the real
    fill price. Sells keep the earlier rule: a LIMIT's own limit, else
    the last price.
    """
    if side == OrderSide.SELL:
        if order_type == OrderType.LIMIT and limit_price is not None:
            return limit_price
        return _safe_last_price_for_risk(ctx, symbol)
    if (
        order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT, OrderType.BRACKET)
        and limit_price is not None
    ):
        return limit_price
    last = _safe_last_price_for_risk(ctx, symbol)
    if order_type == OrderType.STOP_MARKET and stop_price is not None:
        return max(stop_price, last)
    return last


def _safe_last_price_for_risk(ctx: BrokerContext, symbol: str) -> float:
    """Best-effort price for risk-cap math. Falls back to 0.0."""
    try:
        return ctx.price_feed.get_price(symbol)
    except Exception as e:  # noqa: BLE001
        logger.debug("Risk pre-check: price unavailable for %s: %s", symbol, e)
        return 0.0


def _risk_check(
    ctx: BrokerContext,
    side: OrderSide,
    symbol: str,
    qty: float,
    price_for_check: float,
) -> None:
    with ctx.persistence.read() as conn:
        risk_ctx = _state.risk_context(ctx, conn, side, symbol, qty,
                                       price_for_check)
    try:
        ctx.risk_engine.check(risk_ctx)
    except Exception as e:
        raise _RiskRejected(e) from e


class _RiskRejected(Exception):  # noqa: N818 — internal wrapper
    """Internal: carries a risk-engine failure out of the validation steps
    so :func:`submit_order` can rule out a losing duplicate before it
    emits ``order_rejected`` and re-raises the original error."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def _emit_risk_rejection(
    ctx: BrokerContext,
    symbol: str,
    side: OrderSide,
    qty: float,
    error: Exception,
) -> None:
    with ctx.persistence.transaction() as conn:
        ctx.emit(conn, event_type="order_rejected",
                 payload={"symbol": symbol, "side": side.value, "qty": qty,
                          "reason": type(error).__name__, "detail": str(error)})
    ctx.drain_pending_events()


def _microstructure_check(
    ctx: BrokerContext,
    symbol: str,
    side: OrderSide,
    qty: float,
    limit_price: float | None,
    stop_price: float | None,
    target_price: float | None,
    product_type: ProductType = ProductType.DELIVERY,
) -> None:
    """Tick, lot and band checks on the submitted order.

    Lot rule for a SELL of shares the account holds: selling the entire
    current holding, or everything the sell's product may take right now
    (for example all the open INTRADAY shares while DELIVERY shares are
    also held), is accepted even when it is not a lot multiple (the
    odd-lot exit), and an unknown lot never refuses it
    (``missing_lot_size="reject"`` applies to buys and to sells with
    nothing held). A part of a holding must still be a lot multiple.
    Buys are unchanged. Bracket exit legs and the intraday square-off
    are written without this check, so they are never lot-refused.
    """
    cfg = ctx.microstructure_config
    tick, lot, band_pct = symbol_microstructure(ctx, symbol)

    if cfg.enforce_tick_size:
        for label, p in (
            ("limit_price", limit_price),
            ("stop_price", stop_price),
            ("target_price", target_price),
        ):
            validate_tick(p, tick, label)

    if cfg.enforce_lot_size:
        holding: float | None = None
        if side == OrderSide.SELL:
            with ctx.persistence.read() as conn:
                held = _state.symbol_position_qty(ctx, conn, symbol)
                own = (
                    _state.sellable_qty(ctx, conn, symbol, product_type)
                    if held > _QTY_EPSILON else 0.0
                )
            if held > _QTY_EPSILON:
                # Whichever exit this sell matches; otherwise the hint
                # names what this product can sell.
                if abs(qty - held) <= _QTY_EPSILON:
                    holding = held
                elif own > _QTY_EPSILON:
                    holding = own
                else:
                    holding = held
        if cfg.missing_lot_size == MISSING_LOT_REJECT and holding is None:
            # The symbols table always holds a lot for a row it has, so
            # "no lot on record" means the symbol is not in the master.
            with ctx.persistence.read() as conn:
                entry = ctx.symbol_master.get(conn, symbol, ctx.default_exchange)
            require_known_lot(symbol, ctx.default_exchange.value, entry is not None)
        validate_lot(qty, lot, holding=holding)

    # Explicit prices only; the execution price of every fill is checked
    # against the same band on the fill path (book_helpers).
    if cfg.enforce_price_band and band_pct and band_pct > 0:
        prev_close = safe_prev_close(ctx, symbol)
        if prev_close is not None:
            for p in (limit_price, stop_price, target_price):
                if p is not None:
                    validate_band(p, prev_close, band_pct)


def _sellable_check(
    ctx: BrokerContext, symbol: str, qty: float, product_type: ProductType,
) -> None:
    """Early refusal of a sell the inventory cannot cover.

    Same rule as the fill path (:func:`orders.state.sellable_qty`), but
    read outside a transaction: it only spares the caller a queued order
    that would be rejected at fill. The binding check is the one in the
    fill transaction.
    """
    from ..domain.exceptions import InsufficientSharesError  # noqa: PLC0415

    with ctx.persistence.read() as conn:
        held = _state.symbol_position_qty(ctx, conn, symbol)
        sellable = _state.sellable_qty(ctx, conn, symbol, product_type)
    if qty > sellable + _QTY_EPSILON:
        raise InsufficientSharesError(
            f"Only {sellable:g} share(s) of {symbol} are deliverable / "
            f"sellable today as {product_type.value} (held={held:g}; "
            f"in-flight T+1 delivery buys and today's intraday shares "
            f"are not available to every product). Use "
            f"product_type=ProductType.INTRADAY for same-day round-trips, "
            f"or wait for settlement.",
        )


__all__ = ["submit_order"]
