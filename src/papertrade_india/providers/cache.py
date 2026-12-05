"""Local caches used by the price feed.

Two layers:

- :class:`InMemoryShortCache` — sub-second TTL, absorbs bursts (e.g. one
  ``get_positions()`` call asking for 30 quotes).
- :class:`CachedLastKnownProvider` — hour-scale TTL, last line of
  defense when every live provider is down. Pretends to be a
  :class:`MarketDataProvider` so the composite/health layer can
  treat it uniformly.

Both deliberately live outside the broker so they can be shared,
swapped, or replaced (e.g. with Redis) without touching broker code.

Both read the time from ``time_source``, a callable returning epoch
seconds (default :func:`time.time`). A replay passes its own clock so
cache entries age in simulated time rather than wall time.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from threading import RLock

from .base import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


def _key(symbol: str, exchange: str | None) -> str:
    """Cache key. With a venue, ``"BSE:X"`` never collides with ``"NSE:X"``.

    ``exchange=None`` keeps the legacy bare-symbol key so existing
    callers of ``update("X", ...)`` / ``get_price("X")`` are unaffected.
    """
    return f"{exchange.upper()}:{symbol}" if exchange else symbol


class InMemoryShortCache:
    """Tiny TTL cache for the (provider→quote) hot path.

    Used by :class:`papertrade_india.PriceFeed` to avoid hammering an
    upstream when the broker iterates positions in a single tick.
    Thread-safe via ``RLock`` because the limit-order watcher touches
    it from a background thread.

    ``time_source`` returns the current time in epoch seconds; it stamps
    and ages every entry (default :func:`time.time`).
    """

    def __init__(
        self,
        ttl_seconds: float = 5.0,
        *,
        time_source: Callable[[], float] = time.time,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._time = time_source
        # symbol -> (price, time_source() at put, is_real_time)
        self._data: dict[str, tuple[float, float, bool]] = {}
        self._lock = RLock()

    @property
    def ttl_seconds(self) -> float:
        return self._ttl

    def get(
        self, symbol: str, exchange: str | None = None,
    ) -> tuple[float, float, bool] | None:
        """Return ``(price, t, is_real_time)`` if fresh, else ``None``.

        ``t`` is the ``time_source`` reading taken when the entry was put.
        """
        with self._lock:
            entry = self._data.get(_key(symbol, exchange))
            if entry is None:
                return None
            price, t, is_real_time = entry
            if (self._time() - t) >= self._ttl:
                return None
            return price, t, is_real_time

    def put(
        self,
        symbol: str,
        price: float,
        is_real_time: bool = True,
        exchange: str | None = None,
    ) -> None:
        """Store the latest price + its real-time provenance.

        ``is_real_time`` is carried so a cache hit can't launder a
        delayed quote into a real-time one (which would defeat the
        broker's ``enforce_real_time`` guard).
        """
        with self._lock:
            self._data[_key(symbol, exchange)] = (price, self._time(), is_real_time)

    def clear(self) -> None:
        """Drop everything (test helper)."""
        with self._lock:
            self._data.clear()


class CachedLastKnownProvider(MarketDataProvider):
    """Long-lived "last known good" cache, surfaced as a provider.

    When every live provider fails, this is what keeps the broker
    answering — at the cost of staleness. The broker uses
    :attr:`MarketQuote.is_real_time` to detect the staleness path
    (``False`` for cache hits) and the ``enforce_fresh_prices`` mode
    rejects fills served from here.

    ``time_source`` returns the current time in epoch seconds; entries are
    stamped from it as naive local datetimes and aged against it
    (default :func:`time.time`, which matches ``datetime.now()``).
    """

    def __init__(
        self,
        ttl_seconds: int = 60 * 60,
        *,
        time_source: Callable[[], float] = time.time,
    ) -> None:
        self._ttl = int(ttl_seconds)
        self._time = time_source
        self._cache: dict[str, tuple[float, datetime]] = {}
        self._lock = RLock()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._time())

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="long_cache",
            description="Last-known-price cache used as the final fallback.",
            capabilities=(
                ProviderCapability.LAST_PRICE
                | ProviderCapability.SUPPORTS_NSE
                | ProviderCapability.SUPPORTS_BSE
                | ProviderCapability.DELAYED
            ),
            requires_network=False,
            notes="Returns the most recently fetched live price within TTL.",
        )

    @property
    def ttl(self) -> int:
        return self._ttl

    # ── Lifecycle ─────────────────────────────────────────────────────

    def update(
        self, symbol: str, price: float, exchange: str | None = None,
    ) -> None:
        """Record a fresh observation (scoped to ``exchange`` when given)."""
        with self._lock:
            self._cache[_key(symbol, exchange)] = (float(price), self._now())

    def get_price(
        self, symbol: str, exchange: str | None = None,
    ) -> float | None:
        entry = self.get_entry(symbol, exchange)
        return entry[0] if entry is not None else None

    def get_entry(
        self, symbol: str, exchange: str | None = None,
    ) -> tuple[float, datetime] | None:
        """Return ``(price, fetched_at)`` if fresh enough, else ``None``."""
        with self._lock:
            entry = self._cache.get(_key(symbol, exchange))
            if entry is None:
                return None
            price, fetched_at = entry
            if (self._now() - fetched_at).total_seconds() > self._ttl:
                return None
            return price, fetched_at

    def get_quote(
        self, symbol: str, exchange: str | None = None,
    ) -> MarketQuote | None:
        entry = self.get_entry(symbol, exchange)
        if entry is None:
            return None
        price, fetched_at = entry
        return MarketQuote(
            last=price,
            timestamp=fetched_at,
            source="long_cache",
            is_real_time=False,
        )

    def clear(self) -> None:
        """Drop everything (test helper)."""
        with self._lock:
            self._cache.clear()
