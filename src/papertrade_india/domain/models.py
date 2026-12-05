"""Domain models for the India paper broker.

Strict typing, immutable dataclasses (``frozen=True``). The broker mutates
state via the persistence layer — domain objects themselves are values.

These shapes are intentionally close to Alpaca's dataclasses so a caller
that consumes either type sees a familiar interface. The differences
(``exchange``, ``fees_paid``, ``realized_pl``) are India-specific
additions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Literal


class OrderType(str, Enum):
    """Order type.

    - ``MARKET``: fills instantly at last known price (slippage-adjusted).
    - ``LIMIT``: queued, fills when the market crosses the limit price.
    - ``STOP_MARKET``: queued, fires a market order once the stop price
      is touched (BUY: when last >= stop; SELL: when last <= stop).
      Used for stop-losses on long positions and breakout entries.
    - ``STOP_LIMIT``: queued, fires a *limit* order once the stop price
      is touched. Avoids the "stop hits and slips through bad price"
      failure mode at the cost of possibly not filling at all.
    - ``BRACKET``: parent order (entry as MARKET or LIMIT) plus child
      stop-loss + child target. Children auto-cancel each other on
      fill (OCO — One-Cancels-Other) and auto-cancel if the parent is
      cancelled before fill.
    """

    MARKET = "market"
    LIMIT = "limit"
    STOP_MARKET = "stop_market"
    STOP_LIMIT = "stop_limit"
    BRACKET = "bracket"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(str, Enum):
    """Order lifecycle states.

    States used today by the simulator:
      - PENDING: limit order queued, awaiting price condition
      - FILLED: market order or limit order completed
      - PARTIALLY_FILLED: some slices filled, the rest still working
      - CANCELLED: cancelled by the user, by bracket OCO, or (with
        ``rejection_reason`` set) a partially filled order that failed
        fill-time revalidation
      - REJECTED: a queued order that failed fill-time revalidation
        (position cap, funds, sellable shares) before any slice filled;
        ``rejection_reason`` says why
      - EXPIRED: DAY-tif limit order swept at session close

    Submission-time validation failures raise instead and persist no
    order row.
    """

    PENDING = "pending"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class Exchange(str, Enum):
    NSE = "NSE"
    BSE = "BSE"


class ProductType(str, Enum):
    """Indian retail product type, in the Zerodha/Upstox parlance.

    - ``DELIVERY`` (CNC at Zerodha, D at Upstox): T+1 settlement, no
      auto-square-off, attracts STT on delivery rates and DP charges.
      The default for most strategies.
    - ``INTRADAY`` (MIS): same-session round-trip, no DP charge, broker
      auto-squares-off any open MIS positions at 15:15 IST. Modeled
      via :class:`papertrade_india.SettlementEngine`.
    - ``MARGIN``, ``PLEDGE``: explicit "not modeled" sentinels. The
      simulator is cash-equity only; orders submitted with these
      product types raise :class:`papertrade_india.MarginNotSupported`
      so failures are loud rather than silent.

    Out of scope: NRML (overnight derivatives), BO/CO (cover/bracket as
    separate product flags — we model bracket as an order type instead),
    MTF (margin trading).
    """

    DELIVERY = "delivery"
    INTRADAY = "intraday"
    MARGIN = "margin"
    PLEDGE = "pledge"


class TimeInForce(str, Enum):
    """Order lifetime / queueing behavior.

    - ``DAY``: pending until the session ends, then expired by
      :meth:`IndiaPaperBroker.expire_stale_day_orders`. The default.
    - ``GTT`` (Good-Till-Triggered): NSE's persistent stop-style order
      that survives across sessions. Stays PENDING across day rollovers
      until the price condition triggers it or the user cancels.
      Most useful with STOP_MARKET / STOP_LIMIT order types.
    - ``IOC`` (Immediate-Or-Cancel): fill what's immediately available,
      cancel the rest. Reserved — not yet implemented.
    - ``AMO`` (After-Market Order): queues overnight. The watcher fires
      it at the next session open. Supported for MARKET and LIMIT.

    The string is held on :attr:`Order.time_in_force` for back-compat;
    this enum is the authoritative set of values the simulator supports.
    """

    DAY = "DAY"
    GTT = "GTT"
    IOC = "IOC"
    AMO = "AMO"


Currency = Literal["INR", "USD"]


@dataclass(frozen=True)
class Position:
    """Open position with mark-to-market valuation."""

    symbol: str
    exchange: Exchange
    qty: float
    avg_cost: float                  # Per-share economic basis (INR), incl. prorated buy fees
    current_price: float             # Last known market price (or avg_cost if stale)
    market_value: float              # qty * current_price
    cost_basis: float                # qty * avg_cost
    unrealized_pl: float             # market_value - cost_basis
    unrealized_pl_percent: float     # (unrealized_pl / cost_basis) * 100
    entry_date: datetime
    # True when the price feed could not produce a fresh quote and the
    # broker fell back to ``avg_cost``. Lets agents distinguish a real
    # break-even position from a stale-valuation one.
    current_price_stale: bool = False
    # Mark-to-market basis. ``"last"`` is the historical default;
    # ``"bid"`` (long) / ``"ask"`` (short) is what real brokers use to
    # compute exit P&L. Set to ``"mid"`` when only mid is available.
    mark_basis: str = "last"


@dataclass(frozen=True)
class Order:
    """Submitted order (filled, pending, or terminal)."""

    id: str
    symbol: str
    exchange: Exchange
    side: OrderSide
    qty: float
    order_type: OrderType
    status: OrderStatus
    filled_qty: float = 0.0
    filled_avg_price: float | None = None
    limit_price: float | None = None
    fees_paid: float = 0.0           # Total Indian fees on this order
    realized_pl: float = 0.0         # Non-zero on sells (after fees, full round-trip)
    time_in_force: str = "DAY"
    created_at: datetime = field(default_factory=datetime.now)
    filled_at: datetime | None = None
    cancelled_at: datetime | None = None
    expired_at: datetime | None = None
    rejection_reason: str | None = None
    # Stop / Bracket extensions (default ``None`` for plain MARKET/LIMIT).
    stop_price: float | None = None        # STOP_MARKET / STOP_LIMIT
    target_price: float | None = None      # BRACKET take-profit leg
    parent_order_id: str | None = None     # BRACKET child → parent linkage
    product_type: ProductType = ProductType.DELIVERY
    triggered_at: datetime | None = None   # When a STOP transitioned PENDING → working


@dataclass(frozen=True)
class Account:
    """Account summary: cash, holdings value, P&L.

    Settled and unsettled cash (a simplified T+1 model): the proceeds
    of a delivery sell, net of fees, are added to ``cash`` at once and
    can be used to buy again the same day. Until the next trading day
    (the settlement date) they also count in ``unsettled_cash`` and are
    left out of ``settled_cash``, the part a real account would let you
    withdraw. The simulator has no payout or withdrawal operation, so
    the split is reported, never enforced. Intraday trades and T+0 mode
    produce no unsettled cash.

    ``unsettled_cash``:
        Delivery-sell proceeds, net of fees, whose settlement date has
        not arrived on the broker's clock. Defaults to 0.
    ``settled_cash``:
        ``cash - unsettled_cash``, never below zero. It is 0 once
        unsettled proceeds have been spent on a buy, so the two fields
        need not add up to ``cash``. Computed from ``cash`` and
        ``unsettled_cash`` when not given, so it is always a float on a
        constructed ``Account``.
    """

    account_id: str
    equity: float                    # cash + portfolio_value
    cash: float
    portfolio_value: float           # Sum of all positions' market_value
    buying_power: float              # cash minus pending buy-limit notional
    realized_pl_total: float         # Cumulative realized P&L (after fees)
    unrealized_pl_total: float       # Sum across positions
    currency: Currency = "INR"
    updated_at: datetime = field(default_factory=datetime.now)
    unsettled_cash: float = 0.0      # Unsettled delivery-sell proceeds
    settled_cash: float | None = None  # Withdrawable; computed if None

    def __post_init__(self) -> None:
        if self.settled_cash is None:
            object.__setattr__(
                self, "settled_cash",
                max(0.0, self.cash - self.unsettled_cash),
            )


@dataclass(frozen=True)
class Trade:
    """Atomic execution event. One order can produce multiple trades.

    Currently the simulator emits exactly one trade per filled order, but
    the schema is shaped for future partial-fill support.
    """

    id: str
    order_id: str
    symbol: str
    side: OrderSide
    qty: float
    price: float
    fees: float
    realized_pl: float = 0.0         # Only on sells
    executed_at: datetime = field(default_factory=datetime.now)


# Source label the price feed puts on a quote served from its last-known
# cache after every live provider failed.
LONG_CACHE_SOURCE = "long_cache"


@dataclass(frozen=True)
class FillQuote:
    """One quote snapshot that a single fill decision is made from.

    Every check and every number of one fill comes from the same object:
    whether a limit or stop is crossed, the stale and real-time guards,
    the execution price, the book walk and contra-side check (``book``)
    and the band reference (``prev_close``). Fetching again part-way
    through a decision could let one quote pass the guards while another
    sets the price.

    ``book`` is the provider's rich quote (bid/ask/depth/prev close) or
    ``None`` when the feed only offers a bare price. ``is_stale`` means
    the price came from the feed's last-known cache because every live
    provider failed; ``is_real_time`` is the provider's own flag.
    """

    price: float
    is_stale: bool
    is_real_time: bool
    source: str = "unknown"
    fetched_at: datetime | None = None
    book: Any = None

    @property
    def prev_close(self) -> float | None:
        """Previous close carried by the snapshot, or ``None`` if unknown."""
        return getattr(self.book, "prev_close", None) if self.book else None

    @classmethod
    def fetch(cls, feed: Any, symbol: str) -> FillQuote:
        """Take one snapshot of ``symbol`` from ``feed``.

        A live provider's rich quote (bid/ask/depth, real-time flag) is
        used whole. When the feed could only answer from its last-known
        cache, that answer carries no book anyway, so the snapshot is the
        feed's plain ``get_quote`` instead: it applies the feed's own
        staleness rule (a price seeded or fetched moments ago is served
        fresh from the short cache, an older one is stale). Either way
        the decision uses exactly one quote object. A feed with only
        ``get_quote`` gives a price-only snapshot. Errors from the feed
        (``PriceUnavailableError``) propagate.
        """
        get_market_quote = getattr(feed, "get_market_quote", None)
        if callable(get_market_quote):
            mq = get_market_quote(symbol)
            if getattr(mq, "source", None) != LONG_CACHE_SOURCE:
                return cls(
                    price=float(mq.last),
                    is_stale=False,
                    is_real_time=bool(getattr(mq, "is_real_time", False)),
                    source=str(getattr(mq, "source", "unknown")),
                    fetched_at=getattr(mq, "timestamp", None),
                    book=mq,
                )
        q = feed.get_quote(symbol)
        return cls(
            price=float(q.price),
            is_stale=bool(q.is_stale),
            is_real_time=bool(getattr(q, "is_real_time", True)),
            source=str(getattr(q, "source", "unknown")),
            fetched_at=getattr(q, "fetched_at", None),
        )
