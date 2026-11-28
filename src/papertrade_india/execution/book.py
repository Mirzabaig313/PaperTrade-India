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
from dataclasses import dataclass
from datetime import date

from ..domain.models import OrderSide
from ..domain.rules.tick_lot_band import round_to_tick

logger = logging.getLogger(__name__)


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

    Stateful only as far as queue position is concerned: each pending
    limit order reserves a "shares-ahead" slot at its price level. As
    the simulator observes trades at that level, ahead-of-me size
    decreases until the order fills.

    For market orders, the simulator walks the synthesized book to
    produce a realistic VWAP fill plus an impact cost in bps.
    """

    def __init__(self, config: OrderBookConfig | None = None) -> None:
        self.config = config or OrderBookConfig()
        # Per-symbol queue tracking: {(symbol, side, price): shares_ahead}.
        self._queue: dict[tuple[str, str, float], int] = {}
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
    ) -> int:
        """Record that a new limit order is joining the back of the queue
        at ``(symbol, side, price)``. Returns its initial shares-ahead.

        We use the synthesized depth at that level as the ahead-of-me
        seed. Subsequent orders at the same price level stack behind us
        (their ahead = ours + our_qty).
        """
        levels = book.bids if side == OrderSide.BUY else book.asks
        ahead = 0
        for level in levels:
            if math.isclose(level.price, price, rel_tol=0.0, abs_tol=1e-6):
                ahead = level.size
                break
        key = (symbol, side.value, round_to_tick(price, book.tick_size) or price)
        # Stack behind any existing orders we've already queued at this level.
        existing = self._queue.get(key, 0)
        total = ahead + existing
        self._queue[key] = total
        return total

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
        for key in list(self._queue.keys()):
            sym, ks, p = key
            if sym != symbol or ks != resting_side:
                continue
            if not math.isclose(p, price, rel_tol=0.0, abs_tol=1e-4):
                continue
            self._queue[key] = max(0, self._queue[key] - qty)

    def queue_position(
        self,
        symbol: str,
        side: OrderSide,
        price: float,
        tick_size: float,
    ) -> int | None:
        """Current shares-ahead count for a limit at ``(symbol, side, price)``.

        Returns ``None`` if we never recorded a join at that level.
        """
        key = (symbol, side.value, round_to_tick(price, tick_size) or price)
        return self._queue.get(key)

    def clear_queue(self, symbol: str | None = None) -> None:
        """Drop queue state. Optionally narrow to one symbol."""
        if symbol is None:
            self._queue.clear()
            return
        for key in list(self._queue):
            if key[0] == symbol:
                del self._queue[key]


__all__ = [
    "OrderBookConfig",
    "BookLevel",
    "OrderBook",
    "FillSlice",
    "MarketFill",
    "OrderBookSimulator",
]
