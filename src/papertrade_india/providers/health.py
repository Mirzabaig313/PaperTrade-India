"""Per-provider health tracking + circuit breaker.

Every external call must be wrapped in a circuit breaker (per the
backend-rules steering). The breaker has three states:

- CLOSED: requests flow. Failures are counted in a rolling window.
- OPEN: requests fail fast by raising :class:`CircuitOpenError` (a
  :class:`ProviderError`) without touching the wrapped provider, so an
  upstream composite or :class:`PriceFeed` moves on to the next source.
  Triggered on
  ≥ ``failure_threshold`` consecutive failures, or on > 50% failures
  in the rolling window once that window holds at least ``min_calls``
  calls (so one early error is never read as a 100% failure rate).
- HALF_OPEN: after ``open_seconds``, one probe is allowed. On success
  the breaker closes; on failure it re-opens.

Success means "the call returned without raising". An empty answer
(``None`` for an unknown symbol, ``[]`` for a range with no bars) is a
healthy response and is passed through unchanged; only a raised error
counts as a failure. Providers must therefore raise
:class:`ProviderError` on transport failures rather than returning empty.

A failed call is counted and then re-raised as :class:`ProviderError`
(any other exception type is wrapped, with the original as its cause),
so callers can tell an outage from "no data". A call refused because the
breaker is open, or because a recovery probe is already in flight,
raises :class:`CircuitOpenError` and is not counted.

Wrapping is opt-in at construction time:

>>> wrapped = CircuitBreakerProvider(YFinanceProvider("NS"))

The wrapper preserves the underlying provider's :class:`ProviderInfo`
so the registry/CLI sees the original name and capabilities.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from threading import RLock

from .base import (
    OHLCV,
    CircuitOpenError,
    MarketDataProvider,
    MarketQuote,
    ProviderError,
    ProviderInfo,
)

logger = logging.getLogger(__name__)


class _State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class ProviderHealth:
    """Snapshot of a provider's circuit-breaker state.

    Surfaced via :attr:`CircuitBreakerProvider.health` for dashboards
    and the CLI.
    """

    name: str
    state: _State = _State.CLOSED
    consecutive_failures: int = 0
    total_calls: int = 0
    total_failures: int = 0
    last_failure_at: datetime | None = None
    last_success_at: datetime | None = None
    opened_at: float | None = None  # monotonic
    recent_results: deque[bool] = field(default_factory=lambda: deque(maxlen=20))

    @property
    def is_open(self) -> bool:
        return self.state == _State.OPEN

    @property
    def failure_rate(self) -> float:
        """Failure rate over the rolling window (0.0–1.0)."""
        if not self.recent_results:
            return 0.0
        fails = sum(1 for ok in self.recent_results if not ok)
        return fails / len(self.recent_results)


class CircuitBreakerProvider(MarketDataProvider):
    """Wraps a :class:`MarketDataProvider` with a circuit breaker.

    Parameters
    ----------
    inner:
        The provider being wrapped.
    failure_threshold:
        Open after this many consecutive failures. Default 5.
    failure_rate_threshold:
        Open when the rolling window's failure rate exceeds this.
        Default 0.5 (50%).
    window_size:
        Rolling-window size in calls. Default 20.
    min_calls:
        The failure-rate rule only applies once the rolling window holds
        at least this many calls; before that only the consecutive
        rule can open the breaker. Default 10. Capped at ``window_size``
        so the rate rule can always apply once the window is full.
    open_seconds:
        How long the breaker stays OPEN before allowing a probe.
        Default 30 seconds.
    """

    def __init__(
        self,
        inner: MarketDataProvider,
        failure_threshold: int = 5,
        failure_rate_threshold: float = 0.5,
        window_size: int = 20,
        open_seconds: float = 30.0,
        min_calls: int = 10,
    ) -> None:
        self._inner = inner
        self._failure_threshold = int(failure_threshold)
        self._failure_rate_threshold = float(failure_rate_threshold)
        self._min_calls = max(1, min(int(min_calls), int(window_size)))
        self._open_seconds = float(open_seconds)
        self._lock = RLock()
        self._health = ProviderHealth(
            name=inner.name,
            recent_results=deque(maxlen=int(window_size)),
        )

    # ── Pass-through introspection ────────────────────────────────────

    @property
    def info(self) -> ProviderInfo:
        return self._inner.info

    @property
    def inner(self) -> MarketDataProvider:
        return self._inner

    @property
    def health(self) -> ProviderHealth:
        with self._lock:
            return self._health

    # ── Breaker mechanics ─────────────────────────────────────────────

    def _allow_call(self) -> bool:
        """Decide whether to attempt a call to the inner provider."""
        with self._lock:
            if self._health.state == _State.CLOSED:
                return True
            if self._health.state == _State.HALF_OPEN:
                # Already probing — only one in-flight request.
                return False
            # OPEN: check whether to transition to HALF_OPEN.
            opened_at = self._health.opened_at or 0.0
            if (time.monotonic() - opened_at) >= self._open_seconds:
                self._health.state = _State.HALF_OPEN
                logger.info(
                    "Circuit breaker for %s → HALF_OPEN (probing)",
                    self._inner.name,
                )
                return True
            return False

    def _record_success(self) -> None:
        with self._lock:
            self._health.total_calls += 1
            self._health.consecutive_failures = 0
            self._health.last_success_at = datetime.now()
            self._health.recent_results.append(True)
            if self._health.state in (_State.HALF_OPEN, _State.OPEN):
                logger.info(
                    "Circuit breaker for %s → CLOSED",
                    self._inner.name,
                )
            self._health.state = _State.CLOSED
            self._health.opened_at = None

    def _record_failure(self) -> None:
        with self._lock:
            self._health.total_calls += 1
            self._health.total_failures += 1
            self._health.consecutive_failures += 1
            self._health.last_failure_at = datetime.now()
            self._health.recent_results.append(False)
            rate_applies = len(self._health.recent_results) >= self._min_calls
            should_open = (
                self._health.consecutive_failures >= self._failure_threshold
                or (
                    rate_applies
                    and self._health.failure_rate > self._failure_rate_threshold
                )
            )
            if should_open and self._health.state != _State.OPEN:
                self._health.state = _State.OPEN
                self._health.opened_at = time.monotonic()
                logger.warning(
                    "Circuit breaker OPEN for %s "
                    "(consec=%d, rate=%.0f%%, opening for %ss)",
                    self._inner.name,
                    self._health.consecutive_failures,
                    self._health.failure_rate * 100,
                    self._open_seconds,
                )

    def reset(self) -> None:
        """Force the breaker back to CLOSED. For tests + ops."""
        with self._lock:
            self._health.state = _State.CLOSED
            self._health.consecutive_failures = 0
            self._health.opened_at = None
            self._health.recent_results.clear()

    # ── Provider hot path ─────────────────────────────────────────────

    def _refuse(self) -> CircuitOpenError:
        state = self._health.state.value
        return CircuitOpenError(
            f"circuit breaker open for {self._inner.name} ({state}); call not attempted",
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        """Quote from the wrapped provider, guarded by the breaker.

        Returns whatever the provider returned (``None`` included, which
        counts as a success). Raises :class:`CircuitOpenError` when the
        breaker refuses the call, and :class:`ProviderError` after
        recording a failure when the provider raised.
        """
        if not self._allow_call():
            raise self._refuse()
        try:
            quote = self._inner.get_quote(symbol)
        except ProviderError:
            self._record_failure()
            raise
        except Exception as e:  # noqa: BLE001 — any other error counts too, re-raised as ProviderError
            self._record_failure()
            raise ProviderError(f"{type(e).__name__}: {e}") from e
        # ``None`` for an unknown symbol is *not* a circuit-breaker
        # failure — it's the provider correctly saying "not mine". The call
        # completed without raising, so the transport is healthy: count it
        # as a success. Otherwise a half-open probe that hits an unknown
        # symbol never resolves and the breaker stays HALF_OPEN forever.
        self._record_success()
        return quote

    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[OHLCV]:
        """Bars from the wrapped provider, guarded by the breaker.

        Same contract as :meth:`get_quote`: an empty list is a healthy
        answer, a refused call raises :class:`CircuitOpenError`, and a
        provider failure is recorded and re-raised as
        :class:`ProviderError` (never turned into ``[]``).
        """
        if not self._allow_call():
            raise self._refuse()
        try:
            bars = self._inner.get_history(symbol, start, end, interval)
        except ProviderError:
            self._record_failure()
            raise
        except Exception as e:  # noqa: BLE001 — any other error counts too, re-raised as ProviderError
            self._record_failure()
            raise ProviderError(f"{type(e).__name__}: {e}") from e
        # An empty range is a healthy answer too (see ``get_quote``).
        self._record_success()
        return bars

