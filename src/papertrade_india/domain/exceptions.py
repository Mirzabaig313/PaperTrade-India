"""Domain exceptions for the India paper broker.

Every exception is a subclass of ``IndiaPaperBrokerError`` so callers can
catch broadly when they don't care about the specific failure, or narrowly
when they do (e.g. retry on ``PriceUnavailableError`` but reject on
``InsufficientFundsError``).
"""

from __future__ import annotations


class IndiaPaperBrokerError(Exception):
    """Base for all paper broker errors."""


class InsufficientFundsError(IndiaPaperBrokerError):
    """Tried to buy more than available cash allows (incl. fees)."""


class InsufficientSharesError(IndiaPaperBrokerError):
    """Tried to sell more shares than held."""


class MarketClosedError(IndiaPaperBrokerError):
    """Tried to submit an order that executes at market (a MARKET order or
    a BRACKET without an entry limit) outside the REGULAR session."""


class IntradayCutoffError(MarketClosedError):
    """An INTRADAY buy would open intraday exposure after the square-off
    cutoff (``SettlementConfig.auto_square_off_at``) of the running
    session.

    Raised at submission (nothing is written) and at fill time (the
    order is left open, untouched, and as a DAY order expires at the
    close). Intraday sells, which only close exposure, are not affected.
    Subclasses :class:`MarketClosedError` so callers that already handle
    session refusals handle this one too.
    """


class InvalidOrderError(IndiaPaperBrokerError):
    """Order parameters violate constraints.

    Examples: non-positive qty, missing limit price on a limit order.
    """


class PriceUnavailableError(IndiaPaperBrokerError):
    """All price providers failed and no cached price is available."""


class StalePriceRejected(IndiaPaperBrokerError):  # noqa: N818
    """``enforce_fresh_prices=True`` mode rejected a fill because the
    underlying price came from the long-lived cached fallback rather
    than a live provider.

    Use this mode for autonomous-agent deployments where you'd rather
    halt than execute against a price that may be stale by minutes or
    hours.

    Naming: keeps ``raise StalePriceRejected`` readable; the base class
    already carries the ``Error`` suffix.
    """


class OrderNoLongerPending(IndiaPaperBrokerError):  # noqa: N818
    """Internal: a limit order moved out of PENDING between selection
    and fill (e.g. user cancelled while the watcher was working).

    The watcher catches this and skips the order; callers shouldn't
    normally see it.

    Naming: keeps the conditional read (``raise OrderNoLongerPending``)
    rather than a verbose ``OrderNoLongerPendingError``. The base class
    already carries the ``Error`` suffix.
    """


class OrderRejectedAtFill(OrderNoLongerPending):
    """A queued order failed revalidation when it came to fill.

    Raised by the fill paths (limit fills, stop / bracket legs, AMOs)
    *after* the order has been committed to a terminal state with
    ``rejection_reason`` set and an ``order_rejected`` event emitted:
    ``REJECTED`` when nothing had filled yet, ``CANCELLED`` when earlier
    slices had (those shares stay). The original ``RiskViolation``,
    ``InsufficientFundsError`` or ``InsufficientSharesError`` is chained
    as ``__cause__``.

    Subclasses :class:`OrderNoLongerPending` so the watcher and the
    pre-open auction skip the order exactly like one that was cancelled
    under them.
    """


class AccountNotFoundError(IndiaPaperBrokerError):
    """Strict-open mode: tried to attach to an account that doesn't exist."""


class RiskViolation(IndiaPaperBrokerError):  # noqa: N818
    """A pre-trade risk control rejected the order.

    Examples: order notional exceeds ``max_order_notional``, post-fill
    position exceeds ``max_position_notional`` or its share-of-equity cap,
    symbol not in whitelist.

    Naming: keeps ``raise RiskViolation`` readable; the base class
    already carries the ``Error`` suffix.
    """


class KillSwitchActive(RiskViolation):
    """The broker's kill switch is engaged.

    Either ``RiskConfig.kill_switch=True`` or the env var
    ``PAPERTRADE_INDIA_KILL_SWITCH=1``. All orders are rejected until
    cleared.
    """


class IdempotencyConflict(IndiaPaperBrokerError):  # noqa: N818
    """An idempotency key was reused with different request parameters.

    Replaying with the same key + same params is fine (returns the
    stored order). Replaying with the same key + different params is a
    client bug — almost always a key generated too coarsely for its scope.

    Naming: keeps ``raise IdempotencyConflict`` readable; the base class
    already carries the ``Error`` suffix.
    """


class SymbolNotFound(IndiaPaperBrokerError):  # noqa: N818
    """Symbol master is in strict mode and the symbol isn't registered."""


class SymbolDelisted(IndiaPaperBrokerError):  # noqa: N818
    """Symbol exists in the master but has been marked delisted."""


# ── Microstructure rejections ────────────────────────────────────────


class TickSizeViolation(RiskViolation):
    """Limit/stop price isn't aligned to the symbol's tick size.

    Real exchanges reject these outright. The simulator does the same
    when ``EnforceMicrostructure(tick_size=True)`` is on (default).
    """


class LotSizeViolation(RiskViolation):
    """Order qty isn't a multiple of the symbol's lot size.

    For cash equities this is almost always 1 (single-share orders are
    legal). It matters for SME-segment shares, which trade in large
    fixed lots, for a few other cash scrips, and for F&O contracts
    (out of scope).
    """


class LotSizeUnknown(LotSizeViolation):
    """The symbol has no lot size on record and the broker is set to
    refuse such orders (``MicrostructureConfig(missing_lot_size="reject")``).

    Load official lot sizes with ``papertrade-india sync-symbols`` (or
    :func:`papertrade_india.providers.upstox_instruments.sync_symbols_from_upstox`),
    or register the symbol with ``SymbolMaster.upsert``. A subclass of
    :class:`LotSizeViolation`, so existing handlers still catch it.
    """


class PriceBandViolation(RiskViolation):
    """Order would fill outside the symbol's daily price band.

    NSE bands are ±5%/10%/20% off the previous day's close, set by
    the exchange per scrip. Orders that would cross the band freeze
    pending exchange action; here we reject pre-trade to keep the
    simulator deterministic.

    Checked twice: against explicit limit / stop / target prices at
    submission, and against the price an order actually executes at
    (after book walk and slippage) on every fill path. A fill-time
    refusal of a queued order leaves it pending for a later tick.
    """


class InsufficientLiquidityError(IndiaPaperBrokerError):
    """The book cannot supply a market order under the configured model.

    Raised before anything is written when the book is locked against
    the order (bids but no asks for a buy, asks but no bids for a sell,
    shown by a depth ladder or, without one, with the last price at the
    band limit) or when real provider depth, with no synthetic tail
    left inside the daily band, holds fewer shares than the order. A
    synthetic book or tail never declines on size. Market orders fill all or
    nothing, so the order is declined rather than over-reported as
    filled. A queued order (AMO, triggered stop, bracket stop leg)
    refused this way stays pending for a later tick.

    Not a :class:`RiskViolation`: liquidity changes tick to tick, so it
    must never take the permanent fill-time rejection path.
    """


# ── Settlement ───────────────────────────────────────────────────────


class SettlementError(IndiaPaperBrokerError):
    """Settlement bookkeeping failed (very rare — usually a bug)."""


# ── Random simulated rejections ──────────────────────────────────────


class RandomBrokerRejection(IndiaPaperBrokerError):  # noqa: N818
    """Order was rejected by the simulated broker for a non-deterministic
    reason (network, throttle, freeze qty, scrip suspended, …).

    Only raised when :class:`papertrade_india.RejectionConfig` is enabled
    on the broker. Lets agent tests exercise reject-handling code paths
    without hitting a real broker. Naming: keeps ``raise
    RandomBrokerRejection`` readable; the base already carries the
    ``Error`` suffix.
    """


# ── Out-of-scope features ────────────────────────────────────────────


class MarginNotSupported(IndiaPaperBrokerError):  # noqa: N818
    """The simulator is cash-equity only; this order would require
    margin or pledge accounting.

    Raised whenever an order is submitted with ``ProductType.MARGIN``
    or ``ProductType.PLEDGE``. Loud failure beats silent acceptance —
    an agent that thinks it's running margin should know the simulator
    isn't modeling its real-money risk.
    """


class AMOWindowClosedError(IndiaPaperBrokerError):
    """Tried to submit an AMO outside its accepted window.

    Real Indian brokers accept AMO only between the post-close window
    and ~08:58 IST the next morning. Submissions inside the regular
    session are rejected — they should be plain MARKET / LIMIT orders.
    """


# Refusals of a queued order's fill (or of a square-off sale) that depend
# on the market or the clock, not on the order: the order stays open and
# a later attempt may succeed. The watcher logs these as one line and
# retries; they are never a terminal fill-time rejection.
RETRYABLE_FILL_REFUSALS: tuple[type[IndiaPaperBrokerError], ...] = (
    PriceBandViolation,
    InsufficientLiquidityError,
    StalePriceRejected,
    PriceUnavailableError,
    IntradayCutoffError,
)
