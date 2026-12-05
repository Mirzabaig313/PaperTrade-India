"""Yahoo Finance provider.

Path of least resistance: no API key, no signup. Yahoo is delayed
~15 minutes for Indian symbols and the response shape can drift
without notice — keep it as one provider in a chain, not the only one.

Capabilities
------------
- LAST_PRICE, QUOTE (bid/ask when ``fast_info`` exposes them), DELAYED.
- OHLCV_DAILY (via ``ticker.history``).
- NSE (.NS) by default; pass ``exchange_suffix="BO"`` for BSE.

Failures versus "no data"
-------------------------
By default yfinance hides network failures inside ``Ticker.history`` and
returns an empty frame, the same answer as an unknown symbol. Each
history call here passes ``raise_errors=True``, which makes that one call
raise instead (the process-wide yfinance setting is never touched). The
library's "ticker missing" exceptions are read as "no data"; a rate limit
or any other exception becomes :class:`ProviderError`.

A date-range request on a symbol whose timezone lookup fails reports a
missing timezone whether the symbol is unknown or the lookup itself hit a
network error. One plain one-day request then decides: if Yahoo knows the
symbol the range call is reported as a failure, otherwise as empty.

When Yahoo answers an error status with a JSON body, the library raises
its "prices missing" exception for that too. Where the body carried a
``status_code``, the library keeps the number in the exception's
``debug_info``; a server error (5xx), a rate limit (429) or an auth
refusal (401/403) is then a failure, and any other status (404 for an
unknown symbol among them) still reads as "no data". A ``chart.error``
body keeps only its free-text description (its error code and the HTTP
status are dropped), and a body without ``chart`` raises exactly what an
empty chart raises, so both still read as "no data".

On a yfinance without ``raise_errors`` or without the exception classes,
history calls behave as they always did (failures look empty).
"""

from __future__ import annotations

import contextlib
import logging
import re
import warnings
from datetime import date, datetime, timedelta
from typing import Any

from .base import (
    OHLCV,
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderError,
    ProviderInfo,
    is_valid_price,
)

logger = logging.getLogger(__name__)


class YFinanceProvider(MarketDataProvider):
    """Yahoo Finance via the ``yfinance`` package.

    Parameters
    ----------
    exchange_suffix:
        ``"NS"`` for NSE (default), ``"BO"`` for BSE.
    auto_adjust:
        When True (default), ``MarketQuote.adjusted_close`` and the
        history bars are returned with split/dividend adjustments
        applied — the standard backtesting choice. When False, raw
        prices are returned (matching what a real broker contract
        note shows on a non-ex-date day).
    """

    def __init__(
        self,
        exchange_suffix: str = "NS",
        auto_adjust: bool = True,
    ) -> None:
        self.suffix = exchange_suffix.lstrip(".")
        self.auto_adjust = auto_adjust

    @property
    def info(self) -> ProviderInfo:
        caps = (
            ProviderCapability.LAST_PRICE
            | ProviderCapability.QUOTE
            | ProviderCapability.OHLCV_DAILY
            | ProviderCapability.DELAYED
        )
        if self.suffix.upper() == "NS":
            caps |= ProviderCapability.SUPPORTS_NSE
        elif self.suffix.upper() == "BO":
            caps |= ProviderCapability.SUPPORTS_BSE
        return ProviderInfo(
            name="yfinance",
            description="Yahoo Finance via the yfinance Python package.",
            capabilities=caps,
            requires_api_key=False,
            homepage="https://github.com/ranaroussi/yfinance",
            notes="~15 minute delay for Indian symbols.",
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        try:
            import yfinance as yf  # noqa: WPS433 — lazy import is intentional
        except ImportError as e:
            raise ProviderError("yfinance is not installed") from e

        ticker_sym = f"{symbol}.{self.suffix}"
        try:
            ticker = yf.Ticker(ticker_sym)

            # ``fast_info`` is volatile across versions; treat any
            # KeyError/AttributeError as "fast path didn't work".
            last: float | None = None
            bid: float | None = None
            ask: float | None = None
            volume: int | None = None
            prev_close: float | None = None
            day_high: float | None = None
            day_low: float | None = None
            day_open: float | None = None
            try:
                fi = ticker.fast_info
                last = (
                    _f(fi, "lastPrice")
                    or _f(fi, "last_price")
                    or _f(fi, "regularMarketPrice")
                )
                bid = _f(fi, "bid")
                ask = _f(fi, "ask")
                volume = _i(fi, "lastVolume") or _i(fi, "regularMarketVolume")
                prev_close = (
                    _f(fi, "previousClose") or _f(fi, "regularMarketPreviousClose")
                )
                day_high = _f(fi, "dayHigh") or _f(fi, "regularMarketDayHigh")
                day_low = _f(fi, "dayLow") or _f(fi, "regularMarketDayLow")
                day_open = _f(fi, "open") or _f(fi, "regularMarketOpen")
            except Exception:  # noqa: BLE001
                pass

            if last is None:
                # Fall back to the daily history slot. A failed fetch raises
                # here (see ``_history``); "no data" comes back as None.
                hist = _history(ticker, period="1d", auto_adjust=self.auto_adjust)
                if hist is not None and not hist.empty:
                    close = float(hist["Close"].iloc[-1])
                    # A NaN close (no print yet) is "unknown", not a price.
                    last = close if is_valid_price(close) else None
                    if "Volume" in hist.columns:
                        with contextlib.suppress(Exception):
                            volume = int(hist["Volume"].iloc[-1])

            if last is None:
                # Yahoo answered and has no price for this symbol.
                return None

            return MarketQuote(
                last=float(last),
                timestamp=datetime.now(),
                bid=bid,
                ask=ask,
                open=day_open,
                high=day_high,
                low=day_low,
                prev_close=prev_close,
                volume=volume,
                # When auto_adjust is on, last == adjusted close.
                # Otherwise it's the raw print and adjusted_close is
                # not available from this code path.
                adjusted_close=float(last) if self.auto_adjust else None,
                source="yfinance",
                is_real_time=False,  # Yahoo is delayed
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("yfinance failed for %s: %s", symbol, e)
            raise ProviderError(f"yfinance failed for {symbol}: {e}") from e

    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[OHLCV]:
        try:
            import yfinance as yf  # noqa: WPS433
        except ImportError as e:
            raise ProviderError("yfinance is not installed") from e

        try:
            ticker = yf.Ticker(f"{symbol}.{self.suffix}")
            # ``end`` is inclusive here but exclusive in yfinance, so ask
            # for one day past it — otherwise start == end yields no bars.
            hist = _history(
                ticker,
                start=str(start), end=str(end + timedelta(days=1)),
                interval=interval,
                auto_adjust=self.auto_adjust,
            )
        except ProviderError:
            raise
        except Exception as e:  # noqa: BLE001 — any library error is a failed fetch
            raise ProviderError(f"yfinance history failed: {e}") from e
        if hist is None or hist.empty:
            # Yahoo has no bars for this symbol and range (or, on a yfinance
            # without ``raise_errors``, a hidden failure; see module notes).
            return []

        out: list[OHLCV] = []
        for ts, row in hist.iterrows():
            try:
                out.append(
                    OHLCV(
                        timestamp=ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts,
                        open=float(row["Open"]),
                        high=float(row["High"]),
                        low=float(row["Low"]),
                        close=float(row["Close"]),
                        volume=int(row.get("Volume", 0) or 0),
                    )
                )
            except Exception:  # noqa: BLE001 — skip malformed rows
                continue
        return out


# The per-call flag used below is deprecated in favour of a process-wide
# yfinance switch, which this provider must not flip: other code in the
# process may use the library too. Silence only that one message, so the
# provider is not noisy and still works where warnings are errors.
warnings.filterwarnings(
    "ignore",
    message=r"'raise_errors' deprecated",
    category=DeprecationWarning,
)


def _missing_data_errors() -> tuple[type[BaseException], type[BaseException]] | None:
    """yfinance's ``(ticker missing, timezone missing)`` exception classes.

    ``None`` when this yfinance does not expose them; then failures cannot
    be told apart from "no data" and ``raise_errors`` is not used at all.
    """
    try:
        from yfinance.exceptions import (  # noqa: PLC0415, WPS433
            YFTickerMissingError,
            YFTzMissingError,
        )
    except ImportError:
        return None
    return YFTickerMissingError, YFTzMissingError


_STATUS_IN_DEBUG_INFO = re.compile(r"Yahoo status_code = (\d+)")

# Statuses that always mean Yahoo failed: bad or refused auth, rate limit.
# Any 5xx counts too.
_FAILED_STATUSES = frozenset({401, 403, 429})


def _failed_status(exc: BaseException) -> int | None:
    """HTTP status of a "prices missing" error that is really a failure.

    yfinance appends ``(Yahoo status_code = N)`` to the exception's
    ``debug_info`` when Yahoo's JSON body carried a status. Returns ``N``
    for a 5xx, 401, 403 or 429; ``None`` for any other status (404, an
    unknown symbol, among them) and when the exception carries no status,
    so the caller keeps reading it as "no data".
    """
    match = _STATUS_IN_DEBUG_INFO.search(str(getattr(exc, "debug_info", "") or ""))
    if match is None:
        return None
    status = int(match.group(1))
    return status if status >= 500 or status in _FAILED_STATUSES else None


def _no_data_or_raise(exc: BaseException) -> None:
    """Return ``None`` for "no data"; raise when ``exc`` hides a failed fetch."""
    status = _failed_status(exc)
    if status is not None:
        raise ProviderError(f"yfinance: Yahoo answered with status {status}: {exc}") from exc
    return None


def _history(ticker: Any, **kwargs: Any) -> Any:
    """``ticker.history(**kwargs)`` with failures raised, not hidden.

    Returns the frame, or ``None`` when Yahoo says it has no data. Raises
    whatever the library raised for a failed fetch (network error, rate
    limit, outage page); callers map that to :class:`ProviderError`. A
    "prices missing" error that carries a non-404 Yahoo status raises
    :class:`ProviderError` here (see the module notes).

    Uses the per-call ``raise_errors=True`` argument of
    ``Ticker.history`` (present in yfinance 1.8; its deprecation
    warning is filtered at import). Falls back to a plain call, today's
    behaviour, when the argument or the exception classes are missing.
    """
    errors = _missing_data_errors()
    if errors is None:
        return ticker.history(**kwargs)
    missing, tz_missing = errors
    try:
        try:
            return ticker.history(raise_errors=True, **kwargs)
        except TypeError as e:
            if "raise_errors" not in str(e):
                raise
            return ticker.history(**kwargs)
    except tz_missing as e:
        if "start" not in kwargs and "end" not in kwargs:
            return None
        # Unknown symbol, or a timezone lookup that failed on the network:
        # the library reports both the same way. A one-day request skips
        # that lookup, so it tells the two apart.
        try:
            probe = ticker.history(
                period="1d", raise_errors=True,
                auto_adjust=kwargs.get("auto_adjust", True),
            )
        except missing as probe_error:
            return _no_data_or_raise(probe_error)
        if probe is None or probe.empty:
            return None
        raise ProviderError(
            f"yfinance timezone lookup failed for a symbol Yahoo knows: {e}",
        ) from e
    except missing as e:
        return _no_data_or_raise(e)


def _f(obj: object, key: str) -> float | None:
    """Best-effort float extractor that survives missing keys / Nones."""
    try:
        v = obj.get(key) if hasattr(obj, "get") else getattr(obj, key, None)
        if v is None:
            return None
        v = float(v)
        if v != v or v == float("inf") or v == float("-inf"):  # NaN guard
            return None
        return v if v > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _i(obj: object, key: str) -> int | None:
    f = _f(obj, key)
    return int(f) if f is not None else None
