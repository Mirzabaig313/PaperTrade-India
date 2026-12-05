"""Price feed — coordinates the chain of market-data providers.

Backwards-compat layer over :mod:`papertrade_india.providers`. Existing
callers see the same surface they always have:

  - :class:`PriceProvider` Protocol (any object with a ``get_price`` method)
  - :class:`YFinanceProvider`, :class:`JugaadDataProvider`,
    :class:`CachedLastKnownProvider`
  - :class:`PriceFeed` with ``get_price`` and ``get_quote``
  - :class:`Quote` (legacy quote dataclass)

New code should prefer :mod:`papertrade_india.providers` directly:

  >>> from papertrade_india.providers import (
  ...     YFinanceProvider, MedianAggregation, CompositeProvider,
  ...     CircuitBreakerProvider, MarketQuote,
  ... )

The bridge:

- :class:`PriceFeed` accepts both legacy ``PriceProvider`` objects (only
  ``get_price``) and the new :class:`MarketDataProvider` ABC, so old
  test stubs keep working.
- :class:`Quote` and :class:`MarketQuote` are interchangeable in spirit;
  :class:`Quote` is the narrower view (``price``, ``source``,
  ``fetched_at``, ``is_stale``) the broker already consumes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .domain.exceptions import PriceUnavailableError
from .providers import (
    CachedLastKnownProvider,
    InMemoryShortCache,
    JugaadDataProvider,
    MarketDataProvider,
    MarketQuote,
    YFinanceProvider,
)
from .providers.base import CircuitOpenError as _CircuitOpenError
from .providers.base import ProviderError as _ProviderError
from .providers.base import is_valid_price as _is_valid_price

logger = logging.getLogger(__name__)


# ── Legacy types kept for back-compat ────────────────────────────────


@dataclass(frozen=True)
class Quote:
    """A price observation with provenance (legacy view).

    Newer code should prefer :class:`papertrade_india.providers.MarketQuote`,
    which carries bid/ask/volume/OHLC. ``Quote`` keeps the narrower
    surface the broker already consumes (price + source + fetched_at +
    is_stale) so existing callers don't need to migrate.
    is_stale:
        ``True`` only when served from the long-lived fallback cache
        (all live providers failed). The broker's ``enforce_fresh_prices``
        mode rejects fills on these.
    is_real_time:
        ``False`` when the underlying provider is delayed/EOD (e.g.
        yfinance ~15 min) even though the quote is freshly fetched and
        not cache-stale. The broker's opt-in ``enforce_real_time`` mode
        rejects fills on delayed feeds; it defaults off so the public
        delayed providers keep working unchanged.
    """

    price: float
    source: str
    fetched_at: datetime
    is_stale: bool
    is_real_time: bool = True


class PriceProvider(Protocol):
    """Anything with a ``get_price(symbol) -> float | None``.

    Both legacy stubs and the new :class:`MarketDataProvider` satisfy
    this. Kept for backwards compatibility with ``PriceFeed(providers=[...])``.
    """

    def get_price(self, symbol: str) -> float | None:
        ...


# Legacy aliases — kept for ``from papertrade_india import ...``
__all__ = [
    "Quote",
    "PriceProvider",
    "PriceFeed",
    "YFinanceProvider",
    "JugaadDataProvider",
    "CachedLastKnownProvider",
]


# ── Coordinator ───────────────────────────────────────────────────────


class PriceFeed:
    """Multi-provider price feed with fallback chain.

    Tries each provider in order, returns the first non-``None`` price.
    Logs every fallback so degradation is visible in the structured log.

    The class accepts both legacy-shaped ``PriceProvider`` objects and
    new :class:`MarketDataProvider` instances. When a provider is the
    new shape, ``get_quote`` calls flow through ``provider.get_quote()``
    (which carries source/timestamp/staleness directly); when it's the
    legacy shape we fabricate a quote with ``source=type(provider).__name__``
    and ``fetched_at=now``.

    A feed is bound to one venue (``exchange``, default ``"NSE"``). The
    venue picks the default provider chain (Yahoo ``.NS`` + jugaad-data
    for NSE; Yahoo ``.BO`` only for BSE, since jugaad-data is NSE-only)
    and scopes every cache entry, so an NSE price is never served for a
    BSE request. An explicit ``providers`` list is used as given — the
    caller is responsible for pointing those providers at the venue.

    Time
    ----
    ``time_source`` is a callable returning the current time in epoch
    seconds (default :func:`time.time`). Both caches age their entries
    against it, and quotes from legacy ``get_price`` providers are stamped
    from it. For a replay, pass the replay clock, e.g.
    ``time_source=lambda: clock.now().timestamp()``, so advancing the
    clock past the cache TTL fetches a fresh quote. The broker does this
    itself for the default feed it builds when it is given a clock.

    ``reject_future_quotes`` (default False) makes the feed skip any
    provider quote stamped later than ``time_source()``, as if that
    provider had no price, so a replay never sees a price from its own
    future. Live providers stamp their quotes with the present, so under a
    replay clock set in the past a live provider is never served; replay
    against a historical or stub provider whose quotes carry the bar's
    time. A naive quote timestamp is read as local time.
    """

    def __init__(
        self,
        providers: list[PriceProvider | MarketDataProvider] | None = None,
        cache_ttl_seconds: int = 60 * 60,
        short_cache_ttl_seconds: float = 5.0,
        *,
        exchange: str = "NSE",
        time_source: Callable[[], float] | None = None,
        reject_future_quotes: bool = False,
    ) -> None:
        self.exchange = str(getattr(exchange, "value", exchange)).upper()
        if self.exchange not in _DEFAULT_CHAINS:
            raise ValueError(
                f"Unsupported exchange {exchange!r}; "
                f"expected one of {sorted(_DEFAULT_CHAINS)}",
            )
        self.time_source: Callable[[], float] = time_source or time.time
        self.reject_future_quotes = bool(reject_future_quotes)
        self.cache = CachedLastKnownProvider(
            ttl_seconds=cache_ttl_seconds, time_source=self.time_source,
        )
        self.providers: list[PriceProvider | MarketDataProvider] = (
            providers
            if providers is not None
            else _DEFAULT_CHAINS[self.exchange]()
        )
        self._short_cache = InMemoryShortCache(
            ttl_seconds=short_cache_ttl_seconds, time_source=self.time_source,
        )

    def get_price(self, symbol: str) -> float:
        """Backwards-compatible bare-float accessor."""
        return self.get_quote(symbol).price

    def get_quote(self, symbol: str) -> Quote:
        """Fetch a price with provenance.

        Tries the short cache, then each live provider in order, then
        the long-lived cache. Always returns a :class:`Quote` or raises
        :class:`PriceUnavailableError` — never silently degrades.
        """
        # Short cache check — preserves the cached quote's real-time
        # provenance so a delayed feed can't be laundered into a
        # real-time hit (which would defeat enforce_real_time).
        cached = self._short_cache.get(symbol, self.exchange)
        if cached is not None:
            price, t, is_real_time = cached
            return Quote(
                price=price,
                source="short_cache",
                fetched_at=datetime.fromtimestamp(t),
                is_stale=False,
                is_real_time=is_real_time,
            )

        for provider in self.providers:
            quote = self._call_provider(provider, symbol)
            if quote is not None:
                self.cache.update(symbol, quote.last, self.exchange)
                self._short_cache.put(
                    symbol, quote.last, quote.is_real_time, self.exchange,
                )
                # Quote.is_stale historically means "served from the
                # long cache", *not* "delayed feed". A live yfinance
                # quote is delayed but not stale in this sense.
                return Quote(
                    price=quote.last,
                    source=quote.source,
                    fetched_at=quote.timestamp,
                    is_stale=False,
                    is_real_time=quote.is_real_time,
                )

        # Last resort: long-lived cache.
        cached_quote = self.cache.get_quote(symbol, self.exchange)
        if cached_quote is not None:
            logger.warning(
                "Using cached price for %s — all live providers failed "
                "(cache age: %s)",
                symbol, self._now() - cached_quote.timestamp,
            )
            return Quote(
                price=cached_quote.last,
                source=cached_quote.source,
                fetched_at=cached_quote.timestamp,
                is_stale=True,
                is_real_time=False,
            )

        raise PriceUnavailableError(
            f"Cannot fetch price for {symbol} — "
            f"all providers failed and no cached value is available",
        )

    def prime(self, symbol: str, price: float) -> None:
        """Seed the cache (useful in tests, or with EOD bhavcopy data).

        A seed is not a live observation, so it is cached as *not*
        real-time: the broker's ``enforce_real_time`` guard rejects it.
        A non-finite or non-positive seed is ignored (logged), like an
        invalid provider price.
        """
        if not _is_valid_price(price):
            logger.warning("Ignoring invalid seed %r for %s", price, symbol)
            return
        self.cache.update(symbol, price, self.exchange)
        self._short_cache.put(
            symbol, price, is_real_time=False, exchange=self.exchange,
        )

    # ── Internals ─────────────────────────────────────────────────────

    def _now(self) -> datetime:
        """The feed's "now" as a naive local datetime (like ``datetime.now()``)."""
        return datetime.fromtimestamp(self.time_source())

    def _call_provider(
        self,
        provider: PriceProvider | MarketDataProvider,
        symbol: str,
    ) -> MarketQuote | None:
        """Call ``provider`` and normalize its return into a MarketQuote.

        Accepts both legacy ``get_price(symbol) -> float | None`` providers
        and new ``MarketDataProvider``s. A non-finite or non-positive
        price is treated like ``None`` so the chain falls through, and so
        is a quote from the future when ``reject_future_quotes`` is on.
        """
        quote = self._fetch(provider, symbol)
        if quote is not None and not _is_valid_price(quote.last):
            logger.warning(
                "provider %s returned invalid price %r for %s; skipping",
                getattr(provider, "name", type(provider).__name__),
                quote.last, symbol,
            )
            return None
        if quote is not None and self.reject_future_quotes:
            # Read the clock after the fetch, so a quote stamped "now" by
            # the provider is never ahead of it.
            now = self.time_source()
            if quote.timestamp.timestamp() > now:
                logger.debug(
                    "provider %s quote for %s is stamped %s, after the "
                    "feed's now (%s); skipping",
                    getattr(provider, "name", type(provider).__name__),
                    symbol, quote.timestamp.isoformat(),
                    datetime.fromtimestamp(now).isoformat(),
                )
                return None
        return quote

    def _fetch(
        self,
        provider: PriceProvider | MarketDataProvider,
        symbol: str,
    ) -> MarketQuote | None:
        # New-style provider: prefer get_quote when present.
        if isinstance(provider, MarketDataProvider):
            try:
                return provider.get_quote(symbol)
            except _CircuitOpenError as e:
                # An open breaker is a known, already-logged state; keep
                # the per-call note quiet and fall through.
                logger.debug("provider %s skipped: %s", provider.name, e)
                return None
            except _ProviderError as e:
                logger.warning("provider %s raised: %s", provider.name, e)
                return None
            except Exception as e:  # noqa: BLE001 — defensive
                logger.warning(
                    "provider %s raised unexpectedly: %s",
                    provider.name, e,
                )
                return None

        # Legacy-style provider: thin shim.
        try:
            price = provider.get_price(symbol)
        except Exception as e:  # noqa: BLE001 — defensive
            logger.warning(
                "Provider %s raised: %s", type(provider).__name__, e,
            )
            return None
        if price is None:
            return None
        try:
            last = float(price)
        except (TypeError, ValueError):
            return None
        return MarketQuote(
            last=last,
            timestamp=self._now(),
            source=type(provider).__name__,
            is_real_time=False,
        )

    # ── Convenience for new code ─────────────────────────────────────

    def get_market_quote(self, symbol: str) -> MarketQuote:
        """Return the rich :class:`MarketQuote` (bid/ask/volume/OHLC).

        Companion to :meth:`get_quote`. Useful for callers that want
        the full quote shape without going through the legacy
        :class:`Quote` adapter.
        """
        for provider in self.providers:
            quote = self._call_provider(provider, symbol)
            if quote is not None:
                self.cache.update(symbol, quote.last, self.exchange)
                self._short_cache.put(
                    symbol, quote.last, quote.is_real_time, self.exchange,
                )
                return quote
        cached_quote = self.cache.get_quote(symbol, self.exchange)
        if cached_quote is not None:
            return cached_quote
        raise PriceUnavailableError(
            f"Cannot fetch price for {symbol} — all providers failed "
            f"and no cached value is available",
        )


def _nse_chain() -> list[PriceProvider | MarketDataProvider]:
    return [YFinanceProvider("NS"), JugaadDataProvider()]


def _bse_chain() -> list[PriceProvider | MarketDataProvider]:
    # jugaad-data scrapes NSE only — it must not stand in for BSE.
    return [YFinanceProvider("BO")]


_DEFAULT_CHAINS = {"NSE": _nse_chain, "BSE": _bse_chain}


def resilient_feed(
    providers: list[PriceProvider | MarketDataProvider],
    *,
    wrap_circuit_breaker: bool = True,
    **feed_kwargs: object,
) -> PriceFeed:
    """Build a multi-provider :class:`PriceFeed` tuned for "use all sources".

    The chain is consumed first-wins (lowest latency — returns the first
    live quote and short-circuits), so ordering matters: put the
    highest-fidelity real-time feeds first, delayed/EOD sources last,
    e.g. ``[upstox, dhan, finnhub, yfinance]``.

    With ``wrap_circuit_breaker=True`` (default) every new-style
    :class:`MarketDataProvider` is wrapped in a
    :class:`~papertrade_india.providers.CircuitBreakerProvider`, so a
    source that starts failing or lagging is ejected automatically and
    probed back when it recovers — this is what keeps data quality
    stable over time without adding per-quote latency. Inspect
    ``feed.providers[i].health`` for the breaker state.

    Legacy ``get_price`` providers are passed through unwrapped (the
    breaker wraps the new ABC only); they still benefit from PriceFeed's
    built-in short + long caches.

    ``ponytail``: deliberately first-wins, not median. Median consensus
    would make every fill wait for the slowest provider — the opposite
    of the low-lag goal. Cross-source validation belongs in a background
    audit, not the hot fill path.
    """
    chain: list[PriceProvider | MarketDataProvider] = []
    if wrap_circuit_breaker:
        from .providers import CircuitBreakerProvider  # noqa: PLC0415

        for p in providers:
            if isinstance(p, MarketDataProvider) and not isinstance(
                p, CircuitBreakerProvider
            ):
                chain.append(CircuitBreakerProvider(p))
            else:
                chain.append(p)
    else:
        chain = list(providers)
    return PriceFeed(providers=chain, **feed_kwargs)  # type: ignore[arg-type]
