"""Limit-order watcher background loop.

Market orders fill instantly. Limit orders need a loop that periodically
checks if the market crossed the limit price.

Run only if the user wants limit-order support — it's opt-in to keep the
MVP simple. Start with::

    watcher = LimitOrderWatcher(broker, interval_seconds=5)
    watcher.start()

and stop with::

    watcher.stop()
    watcher.join()

The loop is a daemon thread by default, so it does not block process
shutdown if you forget to ``stop()`` it.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from ..domain.exceptions import (
    RETRYABLE_FILL_REFUSALS,
    IntradayCutoffError,
    OrderNoLongerPending,
    OrderRejectedAtFill,
)
from ..domain.models import FillQuote, Order, OrderSide, OrderStatus, OrderType
from ..execution.book import same_price
from ..infrastructure.market_hours import SessionPhase

if TYPE_CHECKING:  # avoid runtime circular import
    from .broker import IndiaPaperBroker

logger = logging.getLogger(__name__)


class LimitOrderWatcher(threading.Thread):
    """Periodically fill pending limit orders that have crossed the market.

    Each tick:
      1. Housekeeping (with ``enforce_market_hours`` on): expire DAY
         orders and AMOs whose own session has closed, run the pre-open
         auction at the first REGULAR tick, and try pending AMOs on
         every REGULAR tick.
      2. In the square-off window, close any open intraday exposure.
         Before the window, on every REGULAR tick (market hours on),
         close intraday exposure left over from an earlier session.
         Both only while the automatic square-off is enabled.
      3. Skip the rest if the market is closed.
      4. Take one quote snapshot (:class:`FillQuote`) per symbol with an
         open limit or stop order.
      5. Trigger crossed stops (and retry the fill of stops already
         triggered), then fill BUY limits when ``price <= limit_price``
         and SELL limits when ``price >= limit_price``. The snapshot that
         decided the cross is handed to the fill, which guards and
         prices from it. With the order-book simulator on and its
         ``queue_gates_limit_fills`` on (both default), a limit whose
         price is exactly the last price fills only once the queue
         estimated ahead of it at that price is worked off; a last
         price beyond the limit fills whatever the queue (see
         :class:`~papertrade_india.execution.book.OrderBookConfig`).
         The queue is worked off once per symbol per tick from the
         snapshot's volume, before any order joins a queue on that
         tick. A limit with no known queue (placed on an earlier broker
         object, a triggered STOP_LIMIT, a bracket's limit entry or
         target leg) joins at the back of the book in the snapshot of
         the first tick that sees it at its price. Waiting on the queue
         is not a refusal: it is logged at DEBUG only and never enters
         the refusal memo. Levels no open limit rests at are
         forgotten every tick. Pre-open auction fills never consult the
         queue: they cross at the equilibrium price.

    Correctness state (what is expired, triggered, filled or still
    exposed) lives in the database and is re-derived every tick, so a
    restart or a missed tick changes nothing. The in-memory state
    besides the once-a-day auction flag is which retryable refusals
    (of orders, and of square-off sales per symbol, reason and day)
    were already logged, and the broker's queue estimate, which a
    restart rebuilds as described in step 5 (so after a restart a
    resting order's place in the queue is an estimate from the book at
    that moment, not where it was).

    Failures inside a tick are logged but never bubble — a flaky price
    feed shouldn't kill the watcher.
    """

    def __init__(
        self,
        broker: IndiaPaperBroker,
        interval_seconds: float = 5.0,
        daemon: bool = True,
        idempotency_cleanup_every: int | None = 100,
        idempotency_ttl_hours: int = 24,
        settle_due_every: int | None = None,
        auto_square_off_intraday: bool = True,
        run_pre_open_auction: bool = True,
        fire_amo_at_open: bool = True,
        expire_day_orders_at_close: bool = True,
    ) -> None:
        """Construct a watcher.

        Parameters
        ----------
        broker:
            The broker to drive.
        interval_seconds:
            Sleep between ticks.
        daemon:
            Whether the thread is a daemon (default True; doesn't block
            process shutdown).
        idempotency_cleanup_every:
            When set, every Nth tick the watcher runs
            ``broker.cleanup_idempotency_keys(idempotency_ttl_hours)`` so
            users get bounded-table-size for free without setting up
            their own cron. ``None`` (default) skips it.
        idempotency_ttl_hours:
            TTL passed to the cleanup call when enabled.
        settle_due_every:
            When set, every Nth tick the watcher runs
            ``broker.settle_due()`` so T+1 rows roll over without an
            external cron.
        auto_square_off_intraday:
            When True (default), every tick in the square-off window
            closes whatever intraday exposure is still open (the same
            pass as :meth:`IndiaPaperBroker.square_off_intraday`); a
            refused or interrupted pass is simply retried on the next
            tick, with a refusal logged as a WARNING once per symbol,
            reason and day and as DEBUG on repeats. The window starts at
            ``SettlementConfig.auto_square_off_at`` and, with
            ``enforce_market_hours`` on, ends at the 15:30 close. With
            ``enforce_market_hours`` on, every REGULAR tick before the
            window also closes intraday shares bought in an earlier
            session (a missed or refused square-off), leaving today's
            intraday shares for the cutoff. Neither pass runs when the
            broker's ``SettlementConfig.auto_square_off_enabled`` is
            False: intraday shares are then only closed by an explicit
            :meth:`IndiaPaperBroker.square_off_intraday` call or a sell.
        run_pre_open_auction:
            Run the pre-open auction at the first REGULAR tick of the day.
        fire_amo_at_open:
            Try pending AMO market orders on every REGULAR tick until
            they fill (an AMO refused at the open is retried later in
            the same session).
        expire_day_orders_at_close:
            Expire DAY orders, and AMOs left unfilled through the first
            session after they were placed, once that session has closed
            (checked every tick from each order's creation time).
        """
        super().__init__(daemon=daemon, name="LimitOrderWatcher")
        self.broker = broker
        self.interval = interval_seconds
        self._stop_event = threading.Event()
        self._idempotency_cleanup_every = idempotency_cleanup_every
        self._idempotency_ttl_hours = idempotency_ttl_hours
        self._settle_due_every = settle_due_every
        self._auto_square_off_intraday = auto_square_off_intraday
        self._run_pre_open_auction = run_pre_open_auction
        self._fire_amo_at_open = fire_amo_at_open
        self._expire_day_orders_at_close = expire_day_orders_at_close
        self._auction_done_today = False
        # order id -> reason of the retryable refusal already logged, so
        # an order refused tick after tick for the same reason logs once.
        self._refusals: dict[str, str] = {}
        # symbol -> (reason, day) of the square-off refusal already
        # logged; a new reason or a new day logs a WARNING again.
        self._square_off_refusals: dict[str, tuple[str, object]] = {}
        self._last_settle_date = None
        self._tick_count = 0

    def run(self) -> None:  # pragma: no cover — exercised via integration
        logger.info(
            "LimitOrderWatcher started (interval=%ss)", self.interval,
        )
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 — defensive
                logger.exception("LimitOrderWatcher tick failed: %s", e)
            self._stop_event.wait(self.interval)

    def tick(self) -> int:
        """Run a single tick. Returns the number of fills.

        Public so tests can drive the watcher deterministically without
        starting a thread.
        """
        self._tick_count += 1
        # Periodic idempotency cleanup, opt-in.
        if (
            self._idempotency_cleanup_every is not None
            and self._tick_count % self._idempotency_cleanup_every == 0
        ):
            try:
                n = self.broker.cleanup_idempotency_keys(
                    hours=self._idempotency_ttl_hours,
                )
                if n:
                    logger.info(
                        "Idempotency cleanup: pruned %d expired key(s)", n,
                    )
            except Exception as e:  # noqa: BLE001 — never let cleanup kill the loop
                logger.exception("Idempotency cleanup failed: %s", e)

        # Periodic T+1 roll, opt-in.
        if (
            self._settle_due_every is not None
            and self._tick_count % self._settle_due_every == 0
        ):
            self._maybe_settle_due()

        # Daily roll: also settle once per day independent of N-tick cadence,
        # so a watcher running at 5s interval doesn't miss a roll just because
        # the user didn't set ``settle_due_every``.
        now = self.broker.clock.now()
        today = now.date()
        if self._last_settle_date != today:
            self._maybe_settle_due()
            self._last_settle_date = today
            self._auction_done_today = False

        # When ``enforce_market_hours`` is off the broker is being
        # driven manually (typical in tests / backtests), so we leave
        # phase-driven housekeeping to the test code rather than firing
        # auction / AMO / expiry against arbitrary wall-clock state.
        phase = self.broker.calendar.current_phase(now)
        run_phase_hooks = self.broker.enforce_market_hours

        # Expire DAY orders whose own session has closed. Runs first and
        # on every tick: the broker decides per order from its creation
        # time and the calendar, so a tick before the open leaves an
        # order queued for today alone, and a watcher started fresh in
        # the morning still expires yesterday's orders before anything
        # can fill them.
        if run_phase_hooks and self._expire_day_orders_at_close:
            try:
                self.broker.expire_stale_day_orders()
            except Exception as e:  # noqa: BLE001 — never kill the loop
                logger.exception("DAY-order expiry failed: %s", e)

        # Pre-open auction at the PRE_OPEN → REGULAR transition: the
        # first REGULAR-phase tick of the day.
        if (
            run_phase_hooks
            and self._run_pre_open_auction
            and not self._auction_done_today
            and phase == SessionPhase.REGULAR
        ):
            try:
                match = self.broker.run_pre_open_auction()
                if match.matched_volume > 0:
                    logger.info(
                        "Pre-open auction: %d shares matched at ₹%.2f",
                        int(match.matched_volume),
                        match.equilibrium_price or 0.0,
                    )
            except Exception as e:  # noqa: BLE001
                logger.exception("Pre-open auction failed: %s", e)
            self._auction_done_today = True

        # Pending AMO market orders: every REGULAR tick, so one refused
        # at the open (band, liquidity, stale quote) is retried later in
        # the same session. A filled AMO is no longer PENDING, so this
        # never fires one twice.
        fills = 0
        if (
            run_phase_hooks
            and self._fire_amo_at_open
            and phase == SessionPhase.REGULAR
        ):
            fills += self._fire_amos()

        # Intraday square-off: every tick in the square-off window, with
        # no "done today" flag. The open intraday exposure is recomputed
        # from what filled each time, so a pass that was refused or
        # interrupted, or shares that filled after an earlier pass, are
        # picked up by the next tick. With market hours on the window is
        # the rest of the REGULAR session after the cutoff. Before the
        # cutoff, on every REGULAR tick (market hours on), intraday
        # shares left open from an earlier session are closed at once
        # rather than waiting for today's cutoff. Both passes are the
        # automatic square-off: with ``SettlementConfig``
        # ``auto_square_off_enabled`` off neither runs.
        if (
            self._auto_square_off_intraday
            and self.broker.settlement.config.auto_square_off_enabled
        ):
            in_window = (
                self.broker.settlement.is_square_off_time(now)
                and (not run_phase_hooks or phase == SessionPhase.REGULAR)
            )
            if in_window:
                self._square_off(carried_over_only=False)
            elif run_phase_hooks and phase == SessionPhase.REGULAR:
                self._square_off(carried_over_only=True)

        if run_phase_hooks and phase != SessionPhase.REGULAR:
            return fills

        # Pull every order type the watcher cares about.
        all_pending = self.broker.get_orders(status=OrderStatus.PENDING, limit=1000)
        partials = self.broker.get_orders(
            status=OrderStatus.PARTIALLY_FILLED, limit=1000,
        )
        open_ids = {o.id for o in all_pending + partials}
        self._refusals = {
            k: v for k, v in self._refusals.items() if k in open_ids
        }
        from ..orders import book_helpers as _book  # noqa: PLC0415

        ctx = self.broker._ctx
        queue_gate = _book.limit_queue_gate_on(ctx)
        if queue_gate:
            # Levels no open limit rests at any more are forgotten, so a
            # filled or cancelled order's queue never delays a new one.
            _book.retain_limit_queues(ctx, all_pending + partials)

        limits: list = []
        stops: list = []
        for o in all_pending + partials:
            if o.order_type == OrderType.LIMIT:
                # Bracket children stay quiet until parent fills.
                if not self._parent_filled(o):
                    continue
                limits.append(o)
            elif o.order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
                # Same gating for stop children.
                if not self._parent_filled(o):
                    continue
                stops.append(o)

        if not limits and not stops:
            return fills

        # One quote snapshot per symbol per tick. The same snapshot
        # decides whether an order is crossed and is handed to the fill,
        # which applies the stale / real-time guards to it and prices
        # from it, so the quote that triggers a fill is the one that
        # prices it.
        symbols = {o.symbol for o in (limits + stops)}
        quotes: dict[str, FillQuote | None] = {}
        for s in symbols:
            try:
                quotes[s] = FillQuote.fetch(self.broker.price_feed, s)
            except Exception as e:  # noqa: BLE001
                logger.warning("Price unavailable for %s: %s", s, e)
                quotes[s] = None
        if queue_gate:
            # Once per symbol per tick, before any order joins a queue on
            # this tick (a level joined now is not worked off until the
            # next one).
            _book.observe_limit_queues(ctx, quotes)

        # ── Stop triggers first: a stop firing this tick could cancel a
        # bracket sibling and shorten the limits list we'd otherwise hit.
        for stop in stops:
            quote = quotes.get(stop.symbol)
            if quote is None or stop.stop_price is None:
                continue
            price = quote.price
            # A STOP_MARKET triggered on an earlier tick is a market
            # order waiting to execute: retry its fill whatever the
            # price does now. The trigger itself happens only once.
            triggered = stop.triggered_at is not None or (
                (stop.side == OrderSide.BUY and price >= stop.stop_price)
                or (stop.side == OrderSide.SELL and price <= stop.stop_price)
            )
            if not triggered:
                continue
            if self._attempt(stop, "stop", self.broker._trigger_stop_order,
                             stop, quote):
                fills += 1

        # ── Limit fills (existing behavior, with bracket-aware gating).
        # Re-pull pending limits because stop triggers may have produced
        # new ones (STOP_LIMIT becomes a LIMIT) or cancelled some
        # (bracket OCO).
        if stops:
            limits = [
                o for o in self.broker.get_orders(
                    status=OrderStatus.PENDING, limit=1000,
                ) + self.broker.get_orders(
                    status=OrderStatus.PARTIALLY_FILLED, limit=1000,
                )
                if o.order_type == OrderType.LIMIT and self._parent_filled(o)
            ]

        for order in limits:
            quote = quotes.get(order.symbol)
            if quote is None or order.limit_price is None:
                continue
            price = quote.price
            # The same price rule the queue levels are matched by, so a
            # last price that differs from the limit only by float noise
            # counts as at the limit for both the cross and the queue.
            at_limit = same_price(price, order.limit_price)
            should_fill = at_limit or (
                (order.side == OrderSide.BUY and price < order.limit_price)
                or (order.side == OrderSide.SELL and price > order.limit_price)
            )
            if not should_fill:
                continue
            if (
                queue_gate and at_limit
                and not _book.limit_queue_allows_fill(ctx, order, quote)
            ):
                # Waiting behind the queue at the limit is the normal
                # course of a resting order, not a refusal: no warning,
                # nothing in the refusal memo.
                logger.debug("Limit order %s waits at ₹%.2f behind the "
                             "queue ahead of it", order.id,
                             order.limit_price)
                continue
            remaining = order.qty - order.filled_qty
            slice_qty = self.broker.partial_fill_config.fill_qty(remaining)
            if slice_qty <= 0:
                continue
            if self._attempt(order, "limit order",
                             self.broker._execute_limit_fill,
                             order, quote, fill_qty=slice_qty):
                fills += 1
        return fills

    def _square_off(self, *, carried_over_only: bool) -> None:
        """Run one square-off pass with this watcher's refusal memo.

        Calls the order layer directly (``broker.square_off_intraday``
        takes no memo) so a symbol refused on every tick logs a WARNING
        once per reason and day, and DEBUG on the repeats.
        """
        from ..orders import state as _orders_state  # noqa: PLC0415

        try:
            ctx = self.broker._ctx
            if carried_over_only:
                n = _orders_state.square_off_carried_over(
                    ctx, refusals=self._square_off_refusals,
                )
            else:
                n = _orders_state.square_off_intraday(
                    ctx, refusals=self._square_off_refusals,
                )
            if n:
                logger.info(
                    "Auto-squared off %d %sintraday position(s)", n,
                    "carried-over " if carried_over_only else "",
                )
        except Exception as e:  # noqa: BLE001
            logger.exception("Auto square-off failed: %s", e)

    def _parent_filled(self, order: Order) -> bool:
        """True unless ``order`` is a bracket child whose parent has not
        filled yet (children stay dormant until then)."""
        if order.parent_order_id is None:
            return True
        parent = self.broker.get_order(order.parent_order_id)
        return parent is not None and parent.status == OrderStatus.FILLED

    def _fire_amos(self) -> int:
        """Try every PENDING AMO market order once. Returns fills."""
        fired = 0
        for o in self.broker.get_orders(status=OrderStatus.PENDING, limit=1000):
            if o.order_type != OrderType.MARKET or o.time_in_force != "AMO":
                continue
            if self._attempt(o, "AMO",
                             self.broker._fill_pending_market_parent, o.id):
                fired += 1
        if fired:
            logger.info("Fired %d AMO market order(s)", fired)
        return fired

    def _attempt(self, order: Order, label: str, fn, *args, **kwargs) -> bool:
        """Run one fill attempt for ``order``; True when it went through.

        Outcomes other than success never escape:

        - Retryable refusals (:data:`RETRYABLE_FILL_REFUSALS`: band,
          liquidity, stale or delayed quote, no price, intraday cutoff)
          leave the order open for a later tick. They are expected, so
          they are logged as one line without a traceback, and only when
          the order is first refused for that reason; repeats of the same
          refusal on later ticks go to DEBUG.
        - :class:`OrderRejectedAtFill`: the fill path already committed
          the rejection and logged it as a WARNING, so it is noted here
          at DEBUG only.
        - :class:`OrderNoLongerPending`: the order was cancelled or
          filled elsewhere between selection and this attempt.
        - Anything else is unexpected and logged with its traceback.
        """
        try:
            fn(*args, **kwargs)
        except OrderRejectedAtFill:
            self._refusals.pop(order.id, None)
            logger.debug("%s %s rejected at fill; it is closed",
                         label.capitalize(), order.id)
            return False
        except OrderNoLongerPending:
            self._refusals.pop(order.id, None)
            logger.debug("%s %s cleared between selection and fill",
                         label.capitalize(), order.id)
            return False
        except RETRYABLE_FILL_REFUSALS as e:
            self._note_refusal(order, label, e)
            return False
        except Exception as e:  # noqa: BLE001 — never let one order kill the tick
            logger.exception("Failed to fill %s %s: %s", label, order.id, e)
            return False
        self._refusals.pop(order.id, None)
        return True

    def _note_refusal(self, order: Order, label: str, error: Exception) -> None:
        """Log a retryable refusal once per order and reason."""
        reason = type(error).__name__
        if self._refusals.get(order.id) == reason:
            logger.debug("%s %s still refused (%s); retrying next tick",
                         label.capitalize(), order.id, reason)
            return
        self._refusals[order.id] = reason
        level = (
            logging.INFO if isinstance(error, IntradayCutoffError)
            else logging.WARNING
        )
        logger.log(level, "%s %s %s %g %s not filled, will retry: %s: %s",
                   label.capitalize(), order.id, order.side.value.upper(),
                   order.qty, order.symbol, reason, error)

    def _maybe_settle_due(self) -> None:
        """Roll T+1 settlements for the broker. Defensive — never raises."""
        try:
            n = self.broker.settle_due()
            if n:
                logger.info("Settled %d T+1 row(s) on watcher tick", n)
        except Exception as e:  # noqa: BLE001
            logger.exception("settle_due failed: %s", e)

    def stop(self) -> None:
        self._stop_event.set()
