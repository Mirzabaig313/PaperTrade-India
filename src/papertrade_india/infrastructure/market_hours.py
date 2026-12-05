"""NSE/BSE trading hours and holiday calendar.

We enforce that market orders submitted outside trading hours are rejected
(or queued, in the case of limit orders). Without this, a caller's
back-of-the-envelope P&L would silently drift from reality.

Hours used:
- NSE/BSE equity continuous session: 09:15 to 15:30 IST, Mon–Fri,
  excluding holidays.
- Pre-open auction: 09:00 to 09:08 IST. Limit orders accepted; no
  continuous fills.
- Closing-session window: 15:40 to 16:00 IST (UCC/AMO accepted).

Holiday data ships as JSON in ``data/nse_holidays_*.json``. Each year's
list can be refreshed independently. The community can keep these files
current via PR.

Time zone: Asia/Kolkata (IST). IST does not observe DST, so this is just
UTC+5:30 year-round.

Session phases
--------------
The simulator models four phases per trading day:
- ``CLOSED``: outside any session window.
- ``PRE_OPEN``: 09:00–09:08, limit orders queue, no continuous fills.
- ``REGULAR``: 09:15–15:30, continuous matching (what we simulate).
- ``POST_CLOSE``: 15:40–16:00, AMO/closing-session window.

The broker's market-orders-only-during-REGULAR rule preserves backward
compatibility (``is_market_open`` returns True only during REGULAR).
``current_phase`` exposes the full state for callers that care.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .holidays import UpstoxHolidayProvider

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover — zoneinfo is std-lib in 3.9+
    from backports.zoneinfo import ZoneInfo  # type: ignore

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
NSE_OPEN = time(9, 15)
NSE_CLOSE = time(15, 30)

# Session phase boundaries.
PRE_OPEN_START = time(9, 0)
PRE_OPEN_END = time(9, 8)
POST_CLOSE_START = time(15, 40)
POST_CLOSE_END = time(16, 0)

# Bundled holiday JSON (``<venue>_holidays_<year>.json``). Read at
# construction time, not bound as a default arg, so tests can repoint it.
DEFAULT_HOLIDAYS_DIR = Path(__file__).resolve().parent.parent / "data"


def _as_ist(dt: datetime) -> datetime:
    """``dt`` in IST; a naive value is taken to be IST already."""
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


class SessionPhase(str, Enum):
    """NSE session phases."""

    CLOSED = "closed"
    PRE_OPEN = "pre_open"
    REGULAR = "regular"
    POST_CLOSE = "post_close"


class NSECalendar:
    """NSE/BSE trading calendar (one venue per instance).

    Holiday lists are loaded from JSON files in the ``data/`` directory
    (one per year). Loading is lazy-friendly: missing or malformed files
    log a warning but don't break the calendar — weekends and explicit
    weekday holidays are still respected for years that *are* loaded.

    Parameters
    ----------
    holidays_dir:
        Override the default data directory (mostly used in tests).
    holiday_provider:
        Optional live source (e.g. ``UpstoxHolidayProvider``) whose
        closures are added on top. Construct it with the same exchange.
    exchange:
        ``"NSE"`` (default) or ``"BSE"``. Selects
        ``<exchange>_holidays_*.json``. For a year with no file for the
        venue, a BSE calendar uses that year's NSE file (the equity
        segments normally close together) and logs that it did. Supply
        BSE-only closures via ``holidays``, ``holiday_provider`` or a
        ``bse_holidays_*.json`` file.

    Coverage: a holiday file may carry ``"complete": false`` to say its
    list is a placeholder. A year counts as covered when a complete file
    lists it, when the live provider returned dates in it, or when the
    caller supplied at least one date in it through ``holidays`` (the
    caller has taken responsibility for that year's list). The first
    time the calendar is asked about a day in a year that is not
    covered, it logs one warning: for that year only weekends and the
    dates it does know are treated as closed. :attr:`covered_years`
    lists the covered years.
    holidays:
        Extra closure dates for this venue, added to whatever the files
        and provider supply. Each year they fall in counts as covered.
        Kept across :meth:`reload`, as are the live provider's dates
        and years (the provider is not called again).
    """

    def __init__(
        self,
        holidays_dir: Path | None = None,
        holiday_provider: UpstoxHolidayProvider | None = None,
        exchange: str = "NSE",
        holidays: Iterable[date] | None = None,
    ) -> None:
        self.holidays_dir = holidays_dir or DEFAULT_HOLIDAYS_DIR
        self.exchange = str(getattr(exchange, "value", exchange)).upper()
        self._extra_holidays: set[date] = set(holidays or ())
        # Dates the live provider returned at construction, re-applied
        # by :meth:`reload` without calling it again.
        self._live_holidays: set[date] = set()
        self._holidays: set[date] = set()
        self._covered_years: set[int] = set()
        self._warned_years: set[int] = set()
        self._load_holidays()
        # Optional live source (Upstox published calendar). Augments the
        # bundled JSON — the API's dates are added on top, and the JSON
        # remains the offline floor if the API is unavailable. Default
        # None keeps NSECalendar() fully offline (hermetic tests).
        if holiday_provider is not None:
            try:
                self._live_holidays = set(holiday_provider.closed_dates())
            except Exception as e:  # noqa: BLE001 — never break the calendar
                logger.warning("Live holiday provider failed: %s", e)
            self._apply_supplied()

    # ── Loading ────────────────────────────────────────────────────────

    def _apply_supplied(self) -> None:
        """Add the caller's and the live provider's dates, and cover
        every year they fall in: the exchange publishes a whole year at a
        time, and a caller who passes dates for a year owns that year."""
        for days in (self._extra_holidays, self._live_holidays):
            self._holidays |= days
            self._covered_years |= {d.year for d in days}

    def _load_holidays(self) -> None:
        self._apply_supplied()
        if not self.holidays_dir.exists():
            logger.warning(
                "Holiday dir %s does not exist; no holidays loaded",
                self.holidays_dir,
            )
            return

        venue = self.exchange.lower()
        own = self._load_files(sorted(self.holidays_dir.glob(f"{venue}_holidays_*.json")))
        if self.exchange != "NSE":
            # Year by year: a venue file wins, and a year the venue has no
            # file for borrows the NSE file for that year.
            borrowed = self._load_files(
                sorted(self.holidays_dir.glob("nse_holidays_*.json")),
                skip_years=own,
            )
            if borrowed:
                logger.info(
                    "No %s holiday file for %s in %s; using the NSE list",
                    self.exchange, sorted(borrowed), self.holidays_dir,
                )

    def _load_files(
        self, paths: list[Path], skip_years: set[int] | None = None,
    ) -> set[int]:
        """Load holiday files; return the years they supplied.

        A file whose dates all fall in ``skip_years`` is left out. A year
        is recorded as covered unless its file says ``"complete": false``.
        """
        loaded: set[int] = set()
        for path in paths:
            try:
                with open(path) as f:
                    data = json.load(f)
                days = [date.fromisoformat(d) for d in data.get("holidays", [])]
            except (OSError, ValueError, json.JSONDecodeError) as e:
                logger.warning("Failed to load holidays from %s: %s", path, e)
                continue
            years = {d.year for d in days}
            declared = data.get("year")
            if isinstance(declared, int):
                years.add(declared)
            if skip_years and years and years <= skip_years:
                continue
            self._holidays.update(days)
            loaded |= years
            if data.get("complete", True):
                self._covered_years |= years
        return loaded

    def reload(self) -> None:
        """Re-read holiday files from disk (useful after PR-merging updates).

        Dates passed through ``holidays`` and those the live provider
        returned at construction are kept, with the years they cover.
        """
        self._holidays.clear()
        self._covered_years.clear()
        self._warned_years.clear()
        self._load_holidays()

    # ── Queries ────────────────────────────────────────────────────────

    def is_holiday(self, d: date) -> bool:
        return d in self._holidays

    @property
    def covered_years(self) -> frozenset[int]:
        """Years this calendar has a complete holiday list for: from a
        complete file, the live provider, or dates the caller supplied."""
        return frozenset(self._covered_years)

    def is_trading_day(self, d: date) -> bool:
        if d.weekday() >= 5:  # Saturday=5, Sunday=6
            return False
        if d.year not in self._covered_years and d.year not in self._warned_years:
            self._warned_years.add(d.year)
            logger.warning(
                "No complete %s holiday list for %d: only weekends and the "
                "dates already known are treated as closed. Supply the "
                "year's holidays (NSECalendar(holidays=...) or a holiday "
                "file) or use a live holiday provider.",
                self.exchange, d.year,
            )
        return not self.is_holiday(d)

    def is_market_open(self, dt: datetime | None = None) -> bool:
        """``True`` if NSE is in the continuous (REGULAR) session at ``dt``.

        Pre-open and post-close phases return False — they're separate
        windows where market orders shouldn't fill at last price. Use
        ``current_phase`` to distinguish them.
        """
        return self.current_phase(dt) == SessionPhase.REGULAR

    def current_phase(self, dt: datetime | None = None) -> SessionPhase:
        """Return the active session phase at ``dt`` (IST).

        - ``REGULAR``    09:15–15:30 (continuous matching)
        - ``PRE_OPEN``   09:00–09:08 (limit orders queue, no fills)
        - ``POST_CLOSE`` 15:40–16:00 (AMO / closing session)
        - ``CLOSED``     anywhere else (incl. weekends and holidays)
        """
        if dt is None:
            dt = datetime.now(IST)
        elif dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        else:
            dt = dt.astimezone(IST)

        if not self.is_trading_day(dt.date()):
            return SessionPhase.CLOSED

        t = dt.time()
        if NSE_OPEN <= t <= NSE_CLOSE:
            return SessionPhase.REGULAR
        if PRE_OPEN_START <= t <= PRE_OPEN_END:
            return SessionPhase.PRE_OPEN
        if POST_CLOSE_START <= t <= POST_CLOSE_END:
            return SessionPhase.POST_CLOSE
        return SessionPhase.CLOSED

    def next_trading_day(self, d: date) -> date:
        """The first trading day strictly after ``d``."""
        candidate = d + timedelta(days=1)
        for _ in range(30):  # bounded: a month of closures is not real
            if self.is_trading_day(candidate):
                return candidate
            candidate += timedelta(days=1)
        return candidate

    def session_date_for(self, dt: datetime) -> date:
        """The trading session an event at ``dt`` (IST) belongs to.

        ``dt``'s own date when that is a trading day and ``dt`` is at or
        before its close (15:30 IST); otherwise, after the close or on a
        weekend or holiday, the next trading day. So an order placed
        Friday evening, or on Saturday, belongs to Monday's session (or
        the next trading day if Monday is a holiday). A naive ``dt`` is
        read as IST.
        """
        dt = _as_ist(dt)
        d = dt.date()
        if self.is_trading_day(d) and dt.time() <= NSE_CLOSE:
            return d
        return self.next_trading_day(d)

    def session_close(self, d: date) -> datetime:
        """When the continuous session on ``d`` closes (15:30 IST)."""
        return datetime.combine(d, NSE_CLOSE, tzinfo=IST)

    def next_open(self, dt: datetime | None = None) -> datetime:
        """Next datetime when the market opens (IST)."""
        if dt is None:
            dt = datetime.now(IST)
        elif dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        else:
            dt = dt.astimezone(IST)

        candidate = dt.replace(
            hour=NSE_OPEN.hour, minute=NSE_OPEN.minute,
            second=0, microsecond=0,
        )
        # If today's open has already passed, look at tomorrow.
        if dt.time() >= NSE_OPEN:
            candidate += timedelta(days=1)
        # Walk forward over weekends and holidays.
        for _ in range(20):  # Bounded loop — ~3 weeks of guard
            if self.is_trading_day(candidate.date()):
                return candidate
            candidate += timedelta(days=1)
        # Shouldn't happen in practice; return the candidate anyway so
        # callers get a deterministic value.
        return candidate
