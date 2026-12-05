"""Synthetic L2 order-book simulator.

A parametric L2 book derived from the provider's
``MarketQuote.bid``/``ask``/``volume``. Market orders walk the book
(price impact = volume-weighted average), and limit orders get a queue
position so they don't fill against ghost liquidity.

Why parametric (vs. a real LOB simulator)?
------------------------------------------
A real LOB needs every market order, cancel, and replace from every
participant in the day's tape — terabytes of data per day. The
parametric book here gets you 80% of the realism with 0% of the data
infrastructure: you tell the simulator "depth at the touch is roughly
0.5% of ADV" and it builds a realistic-shape book on the fly. Tune
``OrderBookConfig.depth_pct_of_adv`` and ``shape_decay`` to match the
liquidity profile of the names you trade.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from ..domain.models import OrderSide
from ..domain.rules.tick_lot_band import round_to_tick

logger = logging.getLogger(__name__)

# Two prices closer than this are the same price (prices sit on a tick
# grid of at least a paisa; this only absorbs float noise).
_PRICE_TOL = 1e-6


def same_price(a: float, b: float) -> bool:
    """True when ``a`` and ``b`` are the same price (within float noise).

    The one rule for matching a resting limit to a queue level: join,
    lookup, observation, retention and clean-up all compare the order's
    own limit price with this, never a price rounded to the tick.
    """
    return math.isclose(a, b, rel_tol=0.0, abs_tol=_PRICE_TOL)


@dataclass(frozen=True)
class OrderBookConfig:
    """Knobs for the parametric L2 book.

    The book has ``levels`` price levels on each side. The size at the
    top of book is ``adv * depth_pct_of_adv``; sizes at deeper levels
    decay geometrically by ``shape_decay`` (0.6 = each next level holds
    60% of the previous). Spreads come from the provider's bid/ask when
    available; with no real bid/ask the broker skips book impact and
    defers to the slippage model so we don't double-charge.

    Defaults are tuned for liquid Indian large-caps (RELIANCE, TCS,
    HDFCBANK). For a small-cap, drop ``depth_pct_of_adv`` to ~0.0005 and
    raise ``default_spread_bps`` to ~25.

    Queue ahead of resting limits
    -----------------------------
    ``queue_gates_limit_fills`` (default True; only acts while
    ``enabled`` is True) makes the estimated queue decide limit fills
    at exactly the limit price. A resting limit at price P fills at
    once when the market trades THROUGH P (last below P for a buy,
    above P for a sell): everything resting at P was taken. When the
    market trades AT P it fills only after the shares estimated ahead
    of it at P have been worked off. Each tick that prints at P reduces
    that estimate by the volume traded since the previous tick (the
    rise in the quote's cumulative day volume). A tick whose quote has
    no volume at all reduces it by ``queue_no_volume_fraction`` of the
    queue the level joined with (at least one share), so on a feed
    without volume an order waits at most ``ceil(1 / fraction)`` ticks
    at its price. A tick at the price whose volume did not rise since
    the previous observation (a replay or stub feed, a provider that
    caches the field or always sends the same number) takes the same
    step, except the first observation after the level was joined, which
    only confirms the join's baseline. So with a day volume that never
    rises an order waits at most ``1 + ceil(1 / fraction)`` ticks at its
    price after the tick its level was joined on (5 at the default
    0.25; a level the watcher joins, after a restart or for a triggered
    stop-limit or bracket target, also spends the joining tick); a tick
    on which volume rose works off exactly the volume traded. A drop in
    the volume (the provider's day counter restarted) only resets the
    baseline. With the option off, or the book
    disabled, a limit fills as soon as the last price reaches it.

    The level a resting limit queues at is its own limit price, as
    given, never re-rounded to the symbol's current tick: an order
    placed on one tick grid keeps its place when the tick later changes
    (a symbol sync), and one placed off the grid (tick enforcement off)
    is tracked at its own price.
    """

    enabled: bool = True               # default ON for active development
    levels: int = 10
    depth_pct_of_adv: float = 0.005    # 0.5% of ADV at the touch
    shape_decay: float = 0.6           # geometric decay per level
    default_spread_bps: float = 5.0    # fallback when bid/ask unknown
    default_adv: float = 100_000.0     # fallback ADV for unknown symbols
    # Almgren impact coefficient: extra slippage on a market order is
    # ``coeff * (qty / adv) ** exponent`` (in bps). 50 bps for 100% of
    # ADV is a reasonable starting point for Indian large-caps.
    almgren_coeff_bps: float = 50.0
    almgren_exponent: float = 0.5      # square-root impact
    # A limit at exactly its price waits for the queue ahead of it (see
    # the class docstring). Off: fills as soon as last reaches the limit.
    queue_gates_limit_fills: bool = True
    # Share of the queue a level joined with that one tick at the price
    # works off when the quote carries no volume. In (0, 1].
    queue_no_volume_fraction: float = 0.25

    def __post_init__(self) -> None:
        if not 0.0 < self.queue_no_volume_fraction <= 1.0:
            raise ValueError(
                f"queue_no_volume_fraction must be in (0, 1], got "
                f"{self.queue_no_volume_fraction!r}",
            )


@dataclass(frozen=True)
class BookLevel:
    """One side of one level of the synthetic L2 book."""

    price: float
    size: int


@dataclass(frozen=True)
class OrderBook:
    """A point-in-time snapshot of the synthetic book."""

    symbol: str
    bids: list[BookLevel]   # descending price (best bid first)
    asks: list[BookLevel]   # ascending price (best ask first)
    last: float
    tick_size: float

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2.0


@dataclass(frozen=True)
class FillSlice:
    """A piece of a market-order fill against one book level."""

    price: float
    qty: int


@dataclass(frozen=True)
class MarketFill:
    """The aggregated fill produced by walking the book."""

    avg_price: float
    filled_qty: int
    slices: list[FillSlice]
    impact_bps: float       # extra cost vs. mid, in bps
    fully_filled: bool      # False when the book ran out of size


class OrderBookSimulator:
    """Parametric L2 book + queue position bookkeeping.

    Stateful only as far as queue position is concerned: a resting
    limit order reserves a "shares-ahead" count at its price level, and
    as the simulator observes trading at that level the count goes down
    until the order may fill (:meth:`observe_tick`, and
    ``OrderBookConfig.queue_gates_limit_fills``).

    The queue is an estimate, kept per price level (symbol, side,
    price), not per order, and in memory only: a new broker object (a
    restart) starts with no queue at all, and a resting order's level
    is joined afresh at the back of the book shown at the first watcher
    tick that sees it. A second order of ours joining a level we already
    track is placed behind the first, and both then wait on that one
    count, which can only make the earlier order wait longer.

    For market orders, the simulator walks the synthesized book to
    produce a realistic VWAP fill plus an impact cost in bps.
    """

    def __init__(self, config: OrderBookConfig | None = None) -> None:
        self.config = config or OrderBookConfig()
        # Per-symbol queue tracking: {(symbol, side, price): shares_ahead}.
        self._queue: dict[tuple[str, str, float], int] = {}
        # Per level: the shares ahead when it was (last) joined, the base
        # for the no-volume fallback; and the cumulative day volume seen
        # at the last observation, the base for the next volume delta.
        self._queue_seed: dict[tuple[str, str, float], int] = {}
        self._queue_volume: dict[tuple[str, str, float], int] = {}
        # Levels joined (or re-joined) and not yet observed: their first
        # observation with an unchanged volume only confirms the baseline.
        self._queue_unobserved: set[tuple[str, str, float]] = set()
        # The watcher thread and order submission both touch the queue.
        self._queue_lock = threading.Lock()
        # (topic, symbol) pairs already reported by :meth:`note_once`.
        self._noted: set[tuple[str, str]] = set()
        # (symbol, exchange) -> (trading session, previous close) last
        # seen in a quote; see :meth:`remember_prev_close`.
        self._prev_close: dict[tuple[str, str], tuple[date, float]] = {}

    def note_once(self, topic: str, symbol: str) -> bool:
        """True the first time ``(topic, symbol)`` is seen by this simulator.

        Lets book diagnostics that would repeat on every fill (for
        example "no previous close, band not applied to the levels") be
        logged once per symbol for the life of the broker.
        """
        key = (topic, symbol)
        if key in self._noted:
            return False
        self._noted.add(key)
        return True

    def remember_prev_close(
        self, symbol: str, exchange: str, session: date, value: float,
    ) -> None:
        """Record the previous close a quote for ``symbol`` carried during
        trading session ``session``.

        In memory only, for the life of this simulator (one per broker):
        it is the band-check fallback for a later quote of the same
        session that arrives without a previous close
        (:meth:`recalled_prev_close`). Never persisted, never fetched.
        """
        self._prev_close[(symbol, exchange)] = (session, value)

    def recalled_prev_close(
        self, symbol: str, exchange: str, session: date,
    ) -> float | None:
        """The previous close remembered for ``symbol`` in ``session``.

        ``None`` when none was seen, or only on a different session: a
        close remembered on an earlier trading day describes that day's
        band, not this one's, and must never reject an order.
        """
        entry = self._prev_close.get((symbol, exchange))
        if entry is None or entry[0] != session:
            return None
        return entry[1]

    # ── Book synthesis ────────────────────────────────────────────────

    def synthesize(
        self,
        symbol: str,
        last: float,
        bid: float | None,
        ask: float | None,
        adv: float | None,
        tick_size: float,
    ) -> OrderBook:
        """Build a synthetic L2 book from the provider's spot data.

        Parameters
        ----------
        symbol:
            The scrip.
        last:
            Last traded price (the anchor when bid/ask unknown).
        bid, ask:
            Real top-of-book quotes when the provider supplies them.
            ``None`` falls back to ``last × (1 ± spread/2)``.
        adv:
            Average daily volume in shares. Drives sizing across levels.
            ``None`` uses :attr:`OrderBookConfig.default_adv`.
        tick_size:
            Per-symbol tick. Levels are spaced one tick apart, like NSE.
        """
        cfg = self.config
        adv_val = adv if adv and adv > 0 else cfg.default_adv

        if bid is None or ask is None or bid >= ask or bid <= 0:
            half_spread = last * (cfg.default_spread_bps / 10000.0) / 2.0
            bid = last - max(half_spread, tick_size / 2.0)
            ask = last + max(half_spread, tick_size / 2.0)
        # Snap each side to the tick grid so levels are realistic.
        bid = round_to_tick(bid, tick_size) or bid
        ask = round_to_tick(ask, tick_size) or ask

        top_size = max(1, int(round(adv_val * cfg.depth_pct_of_adv)))
        bids: list[BookLevel] = []
        asks: list[BookLevel] = []
        for i in range(cfg.levels):
            size = max(1, int(round(top_size * (cfg.shape_decay ** i))))
            bid_price = bid - i * tick_size
            if bid_price > 0:  # never synthesize a non-positive bid (penny stocks)
                bids.append(BookLevel(price=bid_price, size=size))
            asks.append(BookLevel(price=ask + i * tick_size, size=size))

        return OrderBook(
            symbol=symbol,
            bids=bids,
            asks=asks,
            last=last,
            tick_size=tick_size,
        )

    def book_from_levels(
        self,
        symbol: str,
        last: float,
        bids: list[tuple[float, int]] | tuple[tuple[float, int], ...],
        asks: list[tuple[float, int]] | tuple[tuple[float, int], ...],
        tick_size: float,
    ) -> OrderBook:
        """Build a book from a provider's REAL depth ladder.

        Uses the actual ``(price, size)`` levels the provider gave us
        (Upstox delivers 5). The book is extended past the deepest real
        level with a synthetic geometric tail (seeded from the last real
        size, spaced one tick apart) up to ``OrderBookConfig.levels``, so
        orders larger than the real depth fill with a modeled cost.
        ``levels`` at or below the real depth means no tail. Levels with
        a non-positive price are dropped (providers pad empty levels);
        the levels that remain, in the provider's order, come first, so
        index ``< real level count`` is ground truth and the rest is the
        tail. The tail is a price-impact model, not a quantity limit:
        the broker prices a market order larger than real depth plus
        tail by walking both and charging the excess at the last tail
        level (see :meth:`walk_book`). Only a book with no tail at all
        is treated as a hard limit on size.
        """
        cfg = self.config

        def build(levels: list[tuple[float, int]], descending: bool) -> list[BookLevel]:
            out = [BookLevel(price=p, size=s) for p, s in levels if p and p > 0]
            if not out:
                return out
            # Extend with a synthetic tail up to cfg.levels.
            step = -tick_size if descending else tick_size
            last_price = out[-1].price
            last_size = max(1, out[-1].size)
            for i in range(1, cfg.levels - len(out) + 1):
                price = last_price + step * i
                if price <= 0:
                    break
                size = max(1, int(round(last_size * (cfg.shape_decay ** i))))
                out.append(BookLevel(price=price, size=size))
            return out

        return OrderBook(
            symbol=symbol,
            bids=build(list(bids), descending=True),
            asks=build(list(asks), descending=False),
            last=last,
            tick_size=tick_size,
        )

    def walk_book(
        self,
        book: OrderBook,
        side: OrderSide,
        qty: int,
        *,
        extend_last_level: bool = False,
    ) -> MarketFill:
        """Consume size from the appropriate side until ``qty`` is filled.

        Returns a :class:`MarketFill`. If the book runs dry,
        ``fully_filled`` is False and ``filled_qty < qty``; the caller
        decides whether to retry or partial-fill the order.

        ``extend_last_level``: for a book whose deepest levels are
        modelled (a synthetic book or a synthetic tail), running dry is
        not evidence that liquidity is missing. With this flag the
        shares left after the last level are priced at that last
        (worst) level and the fill is complete.

        Impact cost is reported in bps off the mid (positive cost on
        both sides — buys pay above mid, sells receive below).
        """
        levels = book.asks if side == OrderSide.BUY else book.bids
        slices: list[FillSlice] = []
        remaining = int(qty)
        spent = 0.0
        filled = 0

        for level in levels:
            if remaining <= 0:
                break
            take = min(remaining, level.size)
            slices.append(FillSlice(price=level.price, qty=take))
            spent += level.price * take
            filled += take
            remaining -= take

        if extend_last_level and remaining > 0 and levels:
            worst = levels[-1].price
            slices.append(FillSlice(price=worst, qty=remaining))
            spent += worst * remaining
            filled += remaining
            remaining = 0

        # Almgren add-on for orders that try to clear more than ADV.
        # Caller-supplied ADV would let us scale, but the book already
        # reflects ADV; we surface the impact rather than charging again.
        if filled == 0:
            return MarketFill(
                avg_price=0.0,
                filled_qty=0,
                slices=[],
                impact_bps=0.0,
                fully_filled=False,
            )

        avg = spent / filled
        mid = book.mid or book.last
        if side == OrderSide.BUY:
            impact_bps = (avg - mid) / mid * 10000.0
        else:
            impact_bps = (mid - avg) / mid * 10000.0
        return MarketFill(
            avg_price=avg,
            filled_qty=filled,
            slices=slices,
            impact_bps=max(0.0, impact_bps),
            fully_filled=remaining <= 0,
        )

    def almgren_impact_bps(
        self,
        qty: int,
        adv: float | None,
    ) -> float:
        """Stand-alone Almgren impact estimate in bps, for sizing tools.

        ``cost = coeff * (qty / adv) ** exponent`` (bps). Returns 0 when
        ``adv`` is ``None`` or non-positive.
        """
        if not adv or adv <= 0 or qty <= 0:
            return 0.0
        ratio = qty / adv
        return self.config.almgren_coeff_bps * (ratio ** self.config.almgren_exponent)

    # ── Queue position bookkeeping ────────────────────────────────────

    def join_queue(
        self,
        symbol: str,
        side: OrderSide,
        price: float,
        book: OrderBook,
        *,
        volume: int | None = None,
    ) -> int:
        """Record that a new limit order is joining the back of the queue
        at ``(symbol, side, price)``. Returns its initial shares-ahead.

        We use the book's depth at that level as the ahead-of-me seed (0
        when the price is not one of the book's levels). A later join at
        a level already tracked stacks behind it: the level's count
        becomes the depth shown now plus what was already counted.

        The level is identified by ``price`` itself (matched with
        :func:`same_price`), not by ``price`` rounded to the book's tick.

        ``volume``: the cumulative day volume of the quote the book was
        built from, if known; it is the baseline :meth:`observe_tick`
        measures the next volume traded against.
        """
        levels = book.bids if side == OrderSide.BUY else book.asks
        ahead = 0
        for level in levels:
            if same_price(level.price, price):
                ahead = level.size
                break
        with self._queue_lock:
            # Stack behind any existing orders we've already queued at
            # this level.
            key = (self._find_level(symbol, side.value, price)
                   or (symbol, side.value, float(price)))
            existing = self._queue.get(key, 0)
            total = ahead + existing
            self._queue[key] = total
            self._queue_seed[key] = total
            self._queue_unobserved.add(key)
            if volume is not None:
                self._queue_volume[key] = int(volume)
            else:
                self._queue_volume.pop(key, None)
        return total

    def observe_tick(
        self,
        symbol: str,
        last: float,
        volume: int | None,
    ) -> None:
        """Work off the queues of ``symbol`` from one quote observation.

        Call once per symbol per tick, with the quote's last price and
        cumulative day volume (``None`` when the quote has none). For
        every tracked level of ``symbol``:

        - Traded through (``last`` below a BUY level, above a SELL
          level): the level is cleared, shares ahead 0.
        - Traded at the level's price: shares ahead go down by the
          volume traded since the level's previous observation (all of
          it is credited to this price, an estimate). With no volume in
          the quote, or a volume that did not rise since the previous
          observation, they go down by ``queue_no_volume_fraction`` of
          the level's count at join, rounded up, at least one share; a
          volume that did not rise on the first observation after the
          level was joined only confirms the join's baseline. When the
          level has no baseline yet, or the volume dropped (the
          provider's day counter restarted), this observation only sets
          the baseline.
        - Otherwise nothing is worked off.

        Every level's baseline moves to ``volume`` (when given) on every
        call, whatever the price, so volume traded away from a level is
        never credited to it later.
        """
        fraction = self.config.queue_no_volume_fraction
        with self._queue_lock:
            for key in [k for k in self._queue if k[0] == symbol]:
                _, side, price = key
                if side == OrderSide.BUY.value:
                    through = last < price - _PRICE_TOL
                else:
                    through = last > price + _PRICE_TOL
                at_price = same_price(last, price)
                base = self._queue_volume.get(key)
                first = key in self._queue_unobserved
                self._queue_unobserved.discard(key)
                if through:
                    self._queue[key] = 0
                elif at_price:
                    # Volume that did not rise (equal, or lower after a
                    # counter restart or a feed alternating between
                    # servers) takes the fallback step, so no feed can
                    # hold an order at its price forever.
                    stalled = volume is None or (
                        base is not None and volume <= base and not first
                    )
                    if stalled:
                        seed = self._queue_seed.get(key, self._queue[key])
                        # The epsilon keeps float noise (100 * 0.3 =
                        # 30.000000000000004) from rounding up a share.
                        step = max(1, math.ceil(seed * fraction - 1e-9))
                        self._queue[key] = max(0, self._queue[key] - step)
                    elif base is not None and volume > base:
                        self._queue[key] = max(
                            0, self._queue[key] - int(volume - base),
                        )
                if volume is not None:
                    self._queue_volume[key] = int(volume)

    def observe_trade(
        self,
        symbol: str,
        side: OrderSide,
        price: float,
        qty: int,
    ) -> None:
        """Tell the simulator that ``qty`` shares traded at ``price``.

        Decreases the "ahead of me" counter for any of our queued
        limits sitting at that price level. Trade is on the *opposite*
        side from the resting limit, so a buyer hitting the ask reduces
        the ask queue.
        """
        # A buy print eats ask-side queue; a sell print eats bid-side.
        resting_side = "sell" if side == OrderSide.BUY else "buy"
        # Walk all keys at this price for the resting side.
        with self._queue_lock:
            for key in list(self._queue.keys()):
                sym, ks, p = key
                if sym != symbol or ks != resting_side:
                    continue
                if not same_price(p, price):
                    continue
                self._queue[key] = max(0, self._queue[key] - qty)

    def queue_position(
        self,
        symbol: str,
        side: OrderSide,
        price: float,
        tick_size: float | None = None,
    ) -> int | None:
        """Current shares-ahead count for a limit at ``(symbol, side, price)``.

        Returns ``None`` if we never recorded a join at that level (or
        it was forgotten since). This is the number the limit-fill queue
        rule reads: a resting limit at exactly its price fills once it
        is 0.

        ``price`` is the order's own limit price, matched with
        :func:`same_price`. ``tick_size`` is accepted for compatibility
        and ignored: the level is never re-rounded to the current tick.
        """
        with self._queue_lock:
            key = self._find_level(symbol, side.value, price)
            return None if key is None else self._queue[key]

    def tracks_symbol(self, symbol: str) -> bool:
        """True when at least one queue level of ``symbol`` is tracked."""
        with self._queue_lock:
            return any(k[0] == symbol for k in self._queue)

    def retain_queue_levels(
        self,
        levels: Iterable[tuple[str, str, float]],
        *,
        symbols: Iterable[str] | None = None,
    ) -> None:
        """Forget every tracked level not in ``levels``.

        ``levels``: ``(symbol, side value, price)`` of the limit orders
        still resting; prices match with :func:`same_price`. A level
        left by a filled or cancelled order would otherwise count as
        queue ahead of the next order placed at that price.

        ``symbols``: when given, only levels of these symbols are
        considered; levels of other symbols are kept whatever
        ``levels`` holds.
        """
        scope = None if symbols is None else set(symbols)
        wanted: dict[tuple[str, str], list[float]] = {}
        for sym, side, price in levels:
            wanted.setdefault((sym, side), []).append(price)
        with self._queue_lock:
            for key in list(self._queue):
                if scope is not None and key[0] not in scope:
                    continue
                prices = wanted.get((key[0], key[1]), ())
                if not any(same_price(key[2], p) for p in prices):
                    self._drop_level(key)

    def clear_queue(self, symbol: str | None = None) -> None:
        """Drop queue state. Optionally narrow to one symbol."""
        with self._queue_lock:
            if symbol is None:
                self._queue.clear()
                self._queue_seed.clear()
                self._queue_volume.clear()
                self._queue_unobserved.clear()
                return
            for key in list(self._queue):
                if key[0] == symbol:
                    self._drop_level(key)

    def _find_level(
        self, symbol: str, side: str, price: float,
    ) -> tuple[str, str, float] | None:
        """The tracked key of ``(symbol, side, price)``, matched with
        :func:`same_price` (call with the queue lock held)."""
        for key in self._queue:
            if key[0] == symbol and key[1] == side and same_price(key[2], price):
                return key
        return None

    def _drop_level(self, key: tuple[str, str, float]) -> None:
        """Forget one level (call with the queue lock held)."""
        self._queue.pop(key, None)
        self._queue_seed.pop(key, None)
        self._queue_volume.pop(key, None)
        self._queue_unobserved.discard(key)


__all__ = [
    "same_price",
    "OrderBookConfig",
    "BookLevel",
    "OrderBook",
    "FillSlice",
    "MarketFill",
    "OrderBookSimulator",
]
