"""Order-book interaction helpers shared across order modules.

Thin wrappers over :class:`OrderBookSimulator`. Without both a bid and
an ask there is no book to walk, and the caller's slippage-only price
stands. When the quote does describe the book, it binds: a locked
contra side (:func:`require_contra_liquidity`) or real depth too
shallow for the order raises :class:`InsufficientLiquidityError`
(market orders fill all or nothing), book levels outside the daily band
are not tradable, and the execution price must sit inside the band
(:func:`require_price_in_band`).
"""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING, cast

from ..domain.exceptions import (
    InsufficientLiquidityError,
    PriceBandViolation,
    StalePriceRejected,
)
from ..domain.models import FillQuote, OrderSide
from ..domain.rules.tick_lot_band import validate_band
from ..infrastructure.market_hours import IST

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext
    from ..providers.base import MarketQuote

logger = logging.getLogger(__name__)


def symbol_microstructure(
    ctx: BrokerContext,
    symbol: str,
) -> tuple[float, int, float | None]:
    """Resolve (tick_size, lot_size, daily_band_pct) for ``symbol``.

    Falls back to :class:`MicrostructureConfig` defaults when the
    symbol master has no override.
    """
    cfg = ctx.microstructure_config
    with ctx.persistence.read() as conn:
        entry = ctx.symbol_master.get(conn, symbol, ctx.default_exchange)
    if entry is None:
        return (cfg.default_tick_size, cfg.default_lot_size, cfg.default_band_pct)
    tick = entry.tick_size if entry.tick_size is not None else cfg.default_tick_size
    lot = entry.lot_size if entry.lot_size > 0 else cfg.default_lot_size
    band = (
        entry.daily_band_pct
        if entry.daily_band_pct is not None
        else cfg.default_band_pct
    )
    return (tick, lot, band)


def safe_market_quote(ctx: BrokerContext, symbol: str) -> MarketQuote | None:
    """The rich quote for ``symbol``, or ``None`` when it is unavailable."""
    try:
        return ctx.price_feed.get_market_quote(symbol)
    except Exception as e:  # noqa: BLE001 — book data is best-effort
        logger.debug("market quote unavailable for %s: %s", symbol, e)
        return None


def resolve_prev_close(
    ctx: BrokerContext,
    symbol: str,
    prev_close: float | None,
) -> float | None:
    """The previous close the band check uses, given a quote's value.

    A positive ``prev_close`` is used as is and remembered, per symbol
    and exchange, on this broker's book simulator
    (:meth:`OrderBookSimulator.remember_prev_close`). A quote without
    one (``None`` or not positive) falls back to the close remembered
    for the same trading session; ``None`` (band check skipped) only
    when no previous close was seen for the symbol this session.

    The session is :meth:`NSECalendar.session_date_for` of the broker
    clock's now, and the memo is used only while that is today's date
    (a trading day, up to its close). After the close the session is
    the next trading day, whose band rests on a close not seen yet, so
    nothing is remembered or recalled then, and a close remembered on an
    earlier trading day can never reject an order. In memory only:
    never persisted, never fetched from the network.
    """
    now = ctx.clock.now()
    now_ist = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
    session = ctx.calendar.session_date_for(now_ist)
    in_session = session == now_ist.date()
    exchange = ctx.default_exchange.value
    if prev_close is not None and prev_close > 0:
        if in_session:
            ctx.book_sim.remember_prev_close(symbol, exchange, session,
                                             float(prev_close))
        return prev_close
    if not in_session:
        return None
    return ctx.book_sim.recalled_prev_close(symbol, exchange, session)


def safe_prev_close(ctx: BrokerContext, symbol: str) -> float | None:
    """Previous close for the band check, or ``None`` when unknown.

    From the rich quote, falling back to the close remembered earlier in
    the session (:func:`resolve_prev_close`).
    """
    mq = safe_market_quote(ctx, symbol)
    return resolve_prev_close(ctx, symbol,
                              mq.prev_close if mq is not None else None)


def fetch_fill_quote(ctx: BrokerContext, symbol: str) -> FillQuote:
    """Take the one quote snapshot a fill decision is made from.

    See :class:`~papertrade_india.domain.models.FillQuote`. Raises
    ``PriceUnavailableError`` when the feed has nothing at all.
    """
    return FillQuote.fetch(ctx.price_feed, symbol)


def require_fresh_quote(
    ctx: BrokerContext,
    symbol: str,
    quote: FillQuote,
) -> None:
    """Apply the configured freshness guards to the snapshot that fills.

    ``enforce_fresh_prices`` refuses a snapshot served from the
    last-known cache; ``enforce_real_time`` refuses one from a delayed
    feed. Raises :class:`StalePriceRejected` (retryable: the order stays
    open for a later quote).
    """
    fetched = (
        quote.fetched_at.isoformat() if quote.fetched_at is not None
        else "unknown"
    )
    if ctx.enforce_fresh_prices and quote.is_stale:
        raise StalePriceRejected(
            f"Refusing to fill {symbol} at stale cached price "
            f"₹{quote.price:.2f} (fetched {fetched}). "
            f"Disable enforce_fresh_prices=False to allow stale fills."
        )
    if ctx.enforce_real_time and not quote.is_real_time:
        raise StalePriceRejected(
            f"Refusing to fill {symbol} on a delayed feed "
            f"(source {quote.source!r}, fetched {fetched}). "
            f"Use a real-time provider (kite/dhan/upstox/finnhub) or set "
            f"enforce_real_time=False to allow delayed fills."
        )


def _side_has_liquidity(
    best: float | None,
    ladder: tuple[tuple[float, int], ...] | None,
) -> bool:
    """True when one side of the quote shows executable size.

    A depth ladder, when given, decides (a level needs a positive price
    and size; providers pad empty levels with zeros). Otherwise the best
    price does, with a non-positive price treated as absent.
    """
    if ladder:
        return any(p is not None and p > 0 and s is not None and s > 0
                   for p, s in ladder)
    return best is not None and best > 0


def band_limits(
    ctx: BrokerContext,
    symbol: str,
    prev_close: float | None,
) -> tuple[float, float] | None:
    """``(lower, upper)`` of ``symbol``'s daily band, or ``None``.

    ``None`` when the band does not apply: enforcement switched off
    (``MicrostructureConfig.enforce_price_band=False``), no band for the
    symbol, or the previous close unknown (``prev_close`` missing and
    none remembered this session, see :func:`resolve_prev_close`). Same
    bounds as
    :func:`~papertrade_india.domain.rules.tick_lot_band.validate_band`:
    a price strictly above ``upper`` or below ``lower`` is outside.
    """
    if not ctx.microstructure_config.enforce_price_band:
        return None
    _, _, band_pct = symbol_microstructure(ctx, symbol)
    if not band_pct or band_pct <= 0:
        return None
    prev_close = resolve_prev_close(ctx, symbol, prev_close)
    if prev_close is None or prev_close <= 0:
        return None
    return (prev_close * (1.0 - band_pct), prev_close * (1.0 + band_pct))


def _has_ladder(mq: MarketQuote) -> bool:
    """True when the quote carries a depth ladder on either side."""
    return bool(mq.bids) or bool(mq.asks)


def _at_band_limit(
    side: OrderSide,
    last: float,
    limits: tuple[float, float] | None,
    tick_size: float,
) -> bool:
    """True when ``last`` sits at (or past) the band limit ``side`` runs
    into: the upper limit for a BUY, the lower one for a SELL.

    Within half a tick of the computed limit counts, since exchange
    prices sit on the tick grid while ``prev_close * (1 ± band)`` need
    not.
    """
    if limits is None:
        return False
    lower, upper = limits
    tolerance = max(tick_size / 2.0, 1e-9)
    if side == OrderSide.BUY:
        return last >= upper - tolerance
    return last <= lower + tolerance


def require_contra_liquidity(
    symbol: str,
    side: OrderSide,
    qty: float,
    mq: MarketQuote | None,
    *,
    kind: str = "market",
    band: tuple[float, float] | None = None,
    tick_size: float = 0.0,
) -> None:
    """Refuse a fill into a locked book.

    The quote must show the order's own side (bids for a BUY, asks for
    a SELL) and nothing on the contra side, and one of these must hold:

    - the quote carries a real depth ladder, and its contra side has no
      level with a positive price and size (providers pad empty levels
      with zeros); or
    - there is no ladder, the contra best price is missing, and the
      last price is at the daily band limit in the order's direction
      (upper for a BUY, lower for a SELL). ``band`` is that band
      (:func:`band_limits`); when it is ``None`` (previous close
      unknown, no band) this case never applies.

    Anything else is not a locked market. Some providers routinely send
    one-sided or partial top-of-book quotes, so a bare one-sided quote
    away from the band passes and is priced as a quote with neither side
    would be. A quote with neither side (EOD feeds, legacy providers)
    says nothing about the book and always passes.

    Used by market executions and by limit fills (``kind`` only labels
    the message). Raises :class:`InsufficientLiquidityError`.
    """
    if mq is None:
        return
    bids_live = _side_has_liquidity(mq.bid, mq.bids)
    asks_live = _side_has_liquidity(mq.ask, mq.asks)
    if side == OrderSide.BUY:
        own_live, contra_live = bids_live, asks_live
    else:
        own_live, contra_live = asks_live, bids_live
    if not own_live or contra_live:
        return
    if _has_ladder(mq):
        why = "the depth ladder shows no level with size"
    elif _at_band_limit(side, mq.last, band, tick_size):
        why = "the last price is at the daily band limit"
    else:
        return
    if side == OrderSide.BUY:
        raise InsufficientLiquidityError(
            f"Refusing {kind} BUY {qty:g} {symbol}: the book is locked, "
            f"with bids but no ask (no sellers at any price; {why}). The "
            f"order would fill against liquidity that does not exist.",
        )
    raise InsufficientLiquidityError(
        f"Refusing {kind} SELL {qty:g} {symbol}: the book is locked, "
        f"with asks but no bid (no buyers at any price; {why}). The "
        f"order would fill against liquidity that does not exist.",
    )


_FETCH = object()  # sentinel: "prev close not supplied, fetch if needed"


def require_price_in_band(
    ctx: BrokerContext,
    symbol: str,
    price: float,
    prev_close: float | None | object = _FETCH,
) -> None:
    """Refuse an execution price outside the symbol's daily band.

    Applied to the final execution price (after book walk and slippage)
    on every fill path. Same switch, band and prev-close rules as the
    submission check on explicit prices: off with
    ``MicrostructureConfig.enforce_price_band=False``, skipped when the
    band is unset or the previous close is unknown. Raises
    :class:`PriceBandViolation`.

    ``prev_close``: pass it when a rich quote is already in hand (``None``
    meaning the quote has none); omit it and it is fetched only if the
    band applies. Either way a missing value falls back to the close
    remembered earlier in the session (:func:`resolve_prev_close`).
    """
    if not ctx.microstructure_config.enforce_price_band:
        return
    _, _, band_pct = symbol_microstructure(ctx, symbol)
    if not band_pct or band_pct <= 0:
        return
    close = (
        safe_prev_close(ctx, symbol) if prev_close is _FETCH
        else resolve_prev_close(ctx, symbol,
                                cast("float | None", prev_close))
    )
    validate_band(price, close, band_pct)


def _real_level_count(
    ladder: tuple[tuple[float, int], ...] | None,
) -> int:
    """How many levels of ``ladder`` the book keeps as real depth (the
    ones with a positive price, as ``book_from_levels`` keeps them)."""
    return sum(1 for p, _ in (ladder or ()) if p and p > 0)


def maybe_apply_book_impact(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    last_price: float,
    *,
    market_quote: MarketQuote | None = None,
    fallback_price: float | None = None,
) -> float:
    """Walk the configured book; return the VWAP fill price.

    Only kicks in when the provider supplies both a bid and an ask.
    Without them there is no honest book to build, so it returns
    ``fallback_price`` (the caller's slippage-adjusted price; defaults
    to ``last_price``). A sub-share quantity that rounds to zero shares
    is not walked either.

    The book is the provider's real depth plus any synthetic tail
    (``OrderBookConfig.levels``), or a fully synthetic book when the
    provider has no depth. Then, in order:

    1. Band filter. When the daily band applies (:func:`band_limits`,
       previous close from the quote, or the one remembered earlier in
       the session when the quote has none), levels outside it are not
       tradable and are dropped, real and synthetic alike. When no
       previous close is known at all the band cannot be computed:
       nothing is dropped, logged once per symbol at DEBUG. If no level of the
       order's side is left, :class:`PriceBandViolation` is raised.
    2. Depth decision on what is left. If it still contains a synthetic
       level, the book is a price-impact model, not evidence of missing
       liquidity: an order larger than it fills, with the excess priced
       at the last (worst) remaining level. If only real provider depth
       is left (no tail configured, or the tail fell outside the band)
       and it holds fewer shares than ``qty``, the market order is
       declined with :class:`InsufficientLiquidityError` (market orders
       fill all or nothing).

    ``market_quote``: a rich quote the caller already fetched; fetched
    here when omitted.
    """
    if fallback_price is None:
        fallback_price = last_price
    mq = market_quote if market_quote is not None else safe_market_quote(ctx, symbol)
    if (
        mq is None or mq.bid is None or mq.ask is None
        or mq.bid <= 0 or mq.ask <= 0
    ):
        return fallback_price
    wanted = int(round(qty))
    if wanted <= 0:
        return fallback_price
    tick, _, _ = symbol_microstructure(ctx, symbol)
    buying = side == OrderSide.BUY
    if mq.has_depth:
        # Real provider depth (e.g. Upstox 5-level) — walk the true book.
        book = ctx.book_sim.book_from_levels(
            symbol=symbol, last=last_price,
            bids=mq.bids, asks=mq.asks, tick_size=tick,
        )
        real_count = _real_level_count(mq.asks if buying else mq.bids)
    else:
        book = ctx.book_sim.synthesize(
            symbol=symbol, last=last_price, bid=mq.bid, ask=mq.ask,
            adv=float(mq.volume) if mq.volume else None, tick_size=tick,
        )
        real_count = 0
    levels = book.asks if buying else book.bids
    contra = "asks" if buying else "bids"

    limits = band_limits(ctx, symbol, mq.prev_close)
    if limits is None:
        kept = list(enumerate(levels))
        _, _, band_pct = symbol_microstructure(ctx, symbol)
        if (
            ctx.microstructure_config.enforce_price_band
            and band_pct and band_pct > 0
            and resolve_prev_close(ctx, symbol, mq.prev_close) is None
            and ctx.book_sim.note_once("band_unknown", symbol)
        ):
            logger.debug(
                "No previous close for %s: the daily band cannot be "
                "computed, so book levels are not filtered by it.", symbol,
            )
    else:
        lower, upper = limits
        kept = [(i, lv) for i, lv in enumerate(levels)
                if lower <= lv.price <= upper]
        if levels and not kept:
            raise PriceBandViolation(
                f"Refusing market {side.value.upper()} {qty:g} {symbol}: "
                f"every level on the {contra} side of the book is outside "
                f"the daily band [₹{lower:.4f}, ₹{upper:.4f}].",
            )
    modelled = any(i >= real_count for i, _ in kept)
    tradable = [lv for _, lv in kept]
    book = dataclasses.replace(
        book, **{contra: tradable},
    )
    fill = ctx.book_sim.walk_book(book, side, wanted,
                                  extend_last_level=modelled)
    if not fill.fully_filled:
        raise InsufficientLiquidityError(
            f"Refusing market {side.value.upper()} {qty:g} {symbol}: the "
            f"provider's depth can supply only {fill.filled_qty} of "
            f"{wanted} shares on the {contra} side inside the daily band, "
            f"and no synthetic tail extends it (OrderBookConfig.levels="
            f"{ctx.book_sim.config.levels}). Market orders fill all or "
            f"nothing; reduce the quantity or use a LIMIT order.",
        )
    return fill.avg_price


def maybe_join_book_queue(
    ctx: BrokerContext,
    symbol: str,
    side: OrderSide,
    limit_price: float,
) -> None:
    """Record a queue position so ``get_queue_position`` works.

    Soft-fails on any error; queue tracking is observability, not
    correctness-critical.
    """
    try:
        mq = ctx.price_feed.get_market_quote(symbol)
    except Exception:  # noqa: BLE001
        return
    tick, _, _ = symbol_microstructure(ctx, symbol)
    if mq.has_depth:
        book = ctx.book_sim.book_from_levels(
            symbol=symbol, last=mq.last,
            bids=mq.bids, asks=mq.asks, tick_size=tick,
        )
    else:
        book = ctx.book_sim.synthesize(
            symbol=symbol, last=mq.last, bid=mq.bid, ask=mq.ask,
            adv=float(mq.volume) if mq.volume else None, tick_size=tick,
        )
    ctx.book_sim.join_queue(symbol, side, limit_price, book)


__all__ = [
    "symbol_microstructure",
    "safe_market_quote",
    "resolve_prev_close",
    "safe_prev_close",
    "fetch_fill_quote",
    "require_fresh_quote",
    "band_limits",
    "require_contra_liquidity",
    "require_price_in_band",
    "maybe_apply_book_impact",
    "maybe_join_book_queue",
]
