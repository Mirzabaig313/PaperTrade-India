"""T+1 settlement and intraday auto-square-off.

India moved to T+1 settlement in 2023 (full rollout by Jan 2024). The
practical effect on a retail trader, and how the simulator models it:

- A delivery SELL credits its proceeds (net of fees) to ``cash`` at
  trade time, so they can be used to buy again the same day. Until the
  settlement date they count as *unsettled*: the account summary
  reports them as ``unsettled_cash`` and leaves them out of
  ``settled_cash`` (what a real account would let you withdraw). The
  simulator has no payout or withdrawal operation; the split is
  reported, never enforced. Settling moves no cash.
- A delivery BUY debits cash immediately but the shares aren't
  deliverable until the settlement date. You cannot sell what you
  don't have, even if your limit order filled this morning.
- The settlement date is the next *trading* day of the broker's
  exchange calendar, so weekends and that exchange's holidays are
  skipped. An engine with no calendar skips weekends only. A pending
  row keeps the date it was written with.
- INTRADAY (MIS) trades sidestep both: the broker squares off any open
  MIS position at 15:15 IST, no demat involvement, no DP charge, no
  delivery, and no unsettled cash. Nor is there any in T+0 mode.

Real-world deviations we don't model:
- BTST (Buy Today Sell Tomorrow) using auctioned shares — too edge-case.
- T+0 settlement pilot for a small subset of scrips — opt-in to the
  pilot is per-broker.
- T+2 leftovers in BSE for a few weeks during transitions.

This module provides:

- :class:`SettlementMode` — picks the broker's settlement style.
- :class:`SettlementConfig` — one knob: ``auto_square_off_intraday_at``
  (minutes since midnight IST, 15:15 by default).
- :class:`PendingSettlement` — a single row in the queue.
- :class:`SettlementEngine` — drives the queue against the broker.

The broker hosts an instance. Rows are rolled by
``IndiaPaperBroker.settle_due()``, which the limit-order watcher calls
once per day change (and every N ticks with ``settle_due_every``), or
which you call yourself. Reads do not depend on that roll having run:
they compare each row's settlement date with the broker clock.
Persistence lives in a new ``pending_settlements`` table added in
migration v2.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import TYPE_CHECKING

from ..infrastructure.market_hours import IST

if TYPE_CHECKING:  # pragma: no cover
    from ..infrastructure.market_hours import NSECalendar

logger = logging.getLogger(__name__)


class SettlementMode(str, Enum):
    """How the simulator settles cash and shares.

    - ``T_PLUS_1``: realistic Indian settlement (default since v0.2).
      Delivery sells credit spendable cash at once and record a pending
      row; the proceeds count as unsettled (not withdrawable) until the
      next trading day. Buys reduce ``deliverable_qty`` until T+1 — you
      can't sell what you bought today on a delivery account.
    - ``T_PLUS_0``: legacy mode. Cash settles instantly. Use this for
      backtests that pre-date T+1 (NSE's T+1 rollout was Jan 2024) or
      when you want the simpler "money is fungible immediately" model.
    """

    T_PLUS_0 = "T+0"
    T_PLUS_1 = "T+1"


@dataclass(frozen=True)
class SettlementConfig:
    """Runtime knobs for the settlement engine.

    ``mode`` controls the cash-settlement timing. Default is
    :attr:`SettlementMode.T_PLUS_1` to match real Indian retail
    behavior — a fresh delivery buy isn't sellable the same day.
    Pass ``SettlementMode.T_PLUS_0`` for the legacy "instant
    settlement" simplification that was the v0.1.x default.

    ``auto_square_off_at`` is the wall-clock time-of-day in IST when
    intraday positions get forcibly closed (15:15 IST is the
    conventional broker default — NSE itself trades until 15:30, but
    most brokers force-close at 15:15 so any market-impact slack is
    absorbed before close).
    """

    mode: SettlementMode = SettlementMode.T_PLUS_1
    auto_square_off_at: time = time(15, 15)
    auto_square_off_enabled: bool = True


@dataclass(frozen=True)
class PendingSettlement:
    """A pending T+1 cash settlement.

    Fields
    ------
    id:
        UUID hex.
    account_id, symbol:
        Account scope and the underlying symbol.
    side:
        ``"buy"`` or ``"sell"`` — determines whether shares or cash is
        the pending side.
    qty:
        Number of shares involved (informational; cash deltas are
        already in ``account.cash``).
    cash_delta:
        For a sell, the proceeds net of fees, already credited to
        ``account.cash`` at trade time; they count as unsettled until
        ``settle_on``. Always 0 for a buy (buys debit immediately).
    settle_on:
        ISO date the row becomes ``"settled"``.
    status:
        ``"pending"`` until the engine settles it.
    """

    id: str
    account_id: str
    symbol: str
    side: str
    qty: float
    cash_delta: float
    trade_date: date
    settle_on: date
    status: str
    created_at: datetime


# ── DDL ──────────────────────────────────────────────────────────────


SETTLEMENT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS pending_settlements (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    qty REAL NOT NULL,
    cash_delta REAL NOT NULL DEFAULT 0,
    trade_date TEXT NOT NULL,
    settle_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','settled','cancelled')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pending_settlements_due
    ON pending_settlements(account_id, status, settle_on);
"""


# ── Engine ───────────────────────────────────────────────────────────


class SettlementEngine:
    """Drives the T+1 queue and intraday auto-square-off.

    Stateless — all state lives in ``pending_settlements``. Inject one
    into the broker; the broker calls :meth:`enqueue_sell`,
    :meth:`enqueue_buy`, and :meth:`settle_due` at the right moments.

    Square-off is *initiated* here (we identify positions to close);
    the actual broker.sell call happens in the broker so fees, ledger,
    and events flow through the canonical execution path. Keeping the
    engine free of the broker's internals avoids a circular import and
    makes the engine unit-testable.

    ``calendar`` (an :class:`~papertrade_india.NSECalendar`, or anything
    with ``next_trading_day(date) -> date``) sets the settlement date:
    the next trading day of that exchange, skipping its holidays. The
    broker binds its own calendar when it builds its context, so a BSE
    broker settles on the BSE calendar. An engine with no calendar
    (constructed standalone and never bound) falls back to skipping
    weekends only, and so would settle on an exchange holiday.
    """

    def __init__(
        self,
        config: SettlementConfig | None = None,
        calendar: NSECalendar | None = None,
    ) -> None:
        self.config = config or SettlementConfig()
        self.calendar = calendar

    @property
    def mode(self) -> SettlementMode:
        return self.config.mode

    def set_calendar(self, calendar: NSECalendar | None) -> None:
        """Use ``calendar`` for settlement dates from now on.

        Only rows written afterwards are affected: a pending row keeps
        the date it was written with. ``None`` restores the weekend-only
        rule.
        """
        self.calendar = calendar

    def settlement_date(self, trade_date: date) -> date:
        """The date a delivery trade made on ``trade_date`` settles.

        The next trading day of the bound calendar; with no calendar,
        the next weekday.
        """
        if self.calendar is not None:
            return self.calendar.next_trading_day(trade_date)
        return _next_business_day(trade_date)

    # ── Enqueue ──────────────────────────────────────────────────────

    def enqueue_sell(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        symbol: str,
        qty: float,
        cash_credit: float,
        trade_date: date,
        now: datetime,
    ) -> str | None:
        """Record a pending T+1 sell. Returns the row id, or ``None``
        when the engine is in T+0 mode (no row needed).

        ``cash_credit`` is the sale's proceeds net of fees, which the
        caller has already credited to ``account.cash`` (so the user can
        buy back the same day). Settling moves no further cash; the
        amount is what :meth:`unsettled_sell_cash` reports until the
        settlement date (see :meth:`settlement_date`).
        """
        if self.config.mode != SettlementMode.T_PLUS_1:
            return None
        sid = uuid.uuid4().hex[:12]
        settle_on = self.settlement_date(trade_date)
        conn.execute(
            "INSERT INTO pending_settlements "
            "(id, account_id, symbol, side, qty, cash_delta, "
            "trade_date, settle_on, status, created_at) "
            "VALUES (?, ?, ?, 'sell', ?, ?, ?, ?, 'pending', ?)",
            (
                sid, account_id, symbol, qty, cash_credit,
                trade_date.isoformat(), settle_on.isoformat(),
                now.isoformat(),
            ),
        )
        return sid

    def enqueue_buy(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        symbol: str,
        qty: float,
        trade_date: date,
        now: datetime,
    ) -> str | None:
        """Record a pending T+1 buy.

        Tracks ``qty`` shares as undeliverable until T+1. The broker
        uses the ``deliverable_qty(...)`` query to enforce "you can't
        sell shares you bought earlier today on a delivery account."
        Returns the row id (or ``None`` in T+0 mode).
        """
        if self.config.mode != SettlementMode.T_PLUS_1:
            return None
        sid = uuid.uuid4().hex[:12]
        settle_on = self.settlement_date(trade_date)
        conn.execute(
            "INSERT INTO pending_settlements "
            "(id, account_id, symbol, side, qty, cash_delta, "
            "trade_date, settle_on, status, created_at) "
            "VALUES (?, ?, ?, 'buy', ?, 0, ?, ?, 'pending', ?)",
            (
                sid, account_id, symbol, qty,
                trade_date.isoformat(), settle_on.isoformat(),
                now.isoformat(),
            ),
        )
        return sid

    def rescale_pending_buys(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        symbol: str,
        factor: float,
    ) -> int:
        """Multiply the quantity of ``symbol``'s pending buy rows by
        ``factor``. Returns the number of rows changed.

        Called in the transaction of a split or bonus, with the factor
        it applied to the account's position: shares bought for delivery
        and not yet settled are still undelivered after the action, just
        more (or fewer) of them, so :meth:`unsettled_buy_qty` must scale
        with the position. Settled rows are history and sell rows carry
        cash, so neither is touched. A no-op when nothing is pending
        (always, in T+0 mode).
        """
        cur = conn.execute(
            "UPDATE pending_settlements SET qty = qty * ? "
            "WHERE account_id = ? AND symbol = ? AND side = 'buy' "
            "AND status = 'pending'",
            (factor, account_id, symbol),
        )
        return cur.rowcount

    # ── Daily roll ────────────────────────────────────────────────────

    def settle_due(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        as_of: date,
    ) -> int:
        """Mark all rows with ``settle_on <= as_of`` as ``settled``.

        Returns the count rolled. Cash already moved at trade time, so
        no further account.cash mutation is needed; this just retires
        the bookkeeping. For deliverable-qty tracking it's the moment
        a buy turns "free for sale."

        Nothing depends on this running on time: the reads
        (:meth:`unsettled_buy_qty`, :meth:`unsettled_sell_cash`) compare
        ``settle_on`` with their own ``as_of``, so a row whose date has
        passed counts as settled even before it is rolled.
        """
        cur = conn.execute(
            "UPDATE pending_settlements "
            "SET status = 'settled' "
            "WHERE account_id = ? AND status = 'pending' AND settle_on <= ?",
            (account_id, as_of.isoformat()),
        )
        if cur.rowcount:
            logger.info(
                "Settled %d row(s) for account=%s as_of=%s",
                cur.rowcount, account_id, as_of.isoformat(),
            )
        return cur.rowcount

    # ── Deliverable-qty query ────────────────────────────────────────

    def deliverable_qty(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        symbol: str,
        position_qty: float,
        as_of: date,
    ) -> float:
        """Shares of ``symbol`` that are sellable today on a delivery
        account.

        Sellable = position - (sum of unsettled buys still in flight).
        In T+0 mode, unsettled buys is always 0, so this returns
        ``position_qty`` unchanged.
        """
        in_flight = self.unsettled_buy_qty(conn, account_id, symbol, as_of)
        return max(0.0, position_qty - in_flight)

    def unsettled_buy_qty(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        symbol: str,
        as_of: date,
    ) -> float:
        """Shares of ``symbol`` from DELIVERY buys not yet settled.

        Only delivery buys are enqueued, so this is exactly the part of
        the position no product may sell today (an INTRADAY sell may not
        borrow them either). Always 0 in T+0 mode.
        """
        if self.config.mode != SettlementMode.T_PLUS_1:
            return 0.0
        row = conn.execute(
            "SELECT COALESCE(SUM(qty), 0) AS in_flight "
            "FROM pending_settlements "
            "WHERE account_id = ? AND symbol = ? AND side = 'buy' "
            "AND status = 'pending' AND settle_on > ?",
            (account_id, symbol, as_of.isoformat()),
        ).fetchone()
        return float(row["in_flight"]) if row else 0.0

    def unsettled_sell_cash(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        as_of: date,
    ) -> float:
        """Proceeds of DELIVERY sells, net of fees, still unsettled on
        ``as_of``.

        These proceeds are already in ``account.cash`` and can be used
        to buy; they are just not withdrawable yet. A row counts while
        its settlement date is after ``as_of``, whether or not
        :meth:`settle_due` has rolled it, so the answer is right after a
        restart or with no watcher running. Buy rows never count. Always
        0 in T+0 mode (intraday sells are never enqueued).
        """
        if self.config.mode != SettlementMode.T_PLUS_1:
            return 0.0
        row = conn.execute(
            "SELECT COALESCE(SUM(cash_delta), 0) AS unsettled "
            "FROM pending_settlements "
            "WHERE account_id = ? AND side = 'sell' "
            "AND status = 'pending' AND settle_on > ?",
            (account_id, as_of.isoformat()),
        ).fetchone()
        return float(row["unsettled"]) if row else 0.0

    # ── Auto square-off helper ───────────────────────────────────────

    def is_square_off_time(self, now: datetime) -> bool:
        """True when ``now`` (IST) has passed the configured square-off time."""
        if not self.config.auto_square_off_enabled:
            return False
        # Compare time-of-day in IST. ``now`` may be naive (broker uses
        # IST internally) or aware; we treat naive as IST.
        local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        return local.time() >= self.config.auto_square_off_at

    # ── Reads ────────────────────────────────────────────────────────

    def list_pending(
        self,
        conn: sqlite3.Connection,
        account_id: str,
        limit: int = 100,
    ) -> list[PendingSettlement]:
        """All pending rows for an account, oldest first."""
        rows = conn.execute(
            "SELECT * FROM pending_settlements "
            "WHERE account_id = ? AND status = 'pending' "
            "ORDER BY settle_on ASC, created_at ASC LIMIT ?",
            (account_id, limit),
        ).fetchall()
        return [_row_to_pending(r) for r in rows]


# ── Helpers ──────────────────────────────────────────────────────────


def _next_business_day(d: date) -> date:
    """Naive next-business-day: skip weekends.

    The fallback for an engine with no calendar bound (see
    :meth:`SettlementEngine.settlement_date`); it does not know
    exchange holidays.
    """
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:  # Sat=5, Sun=6
        nxt += timedelta(days=1)
    return nxt


def _row_to_pending(row: sqlite3.Row) -> PendingSettlement:
    return PendingSettlement(
        id=row["id"],
        account_id=row["account_id"],
        symbol=row["symbol"],
        side=row["side"],
        qty=float(row["qty"]),
        cash_delta=float(row["cash_delta"]),
        trade_date=date.fromisoformat(row["trade_date"]),
        settle_on=date.fromisoformat(row["settle_on"]),
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )
