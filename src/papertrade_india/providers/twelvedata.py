"""Twelve Data provider — REST API with a free tier.

Free tier: 800 requests/day, 8 req/min. API key required (env
``TWELVE_DATA_API_KEY`` by default). Twelve Data covers Indian equities
on both NSE (``:NSE``) and BSE (``:BSE``) — pass ``exchange="NSE"`` or
``"BSE"`` at construction time.

Capabilities
------------
- LAST_PRICE, QUOTE (last/open/high/low/prev_close/volume + 52w hi/lo)
- OHLCV_DAILY
- DELAYED on free tier (real-time costs more)

Errors
------
An unknown symbol (code 404) or a payload that clearly says no data is
available for the requested dates answers empty (``None`` / ``[]``).
Authentication, plan, rate-limit (429) and server errors, and any other
error payload, raise :class:`ProviderError`.

A date range with no trading days comes back as HTTP 400 with the body
``{"code": 400, "message": "No data is available on the specified dates.
Try setting different start/end dates.", "status": "error", ...}``. The
same payload in an HTTP 200 body is read the same way.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
from datetime import date, datetime
from http.client import HTTPException
from urllib.error import HTTPError

from .base import (
    OHLCV,
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderError,
    ProviderInfo,
)

logger = logging.getLogger(__name__)

_BASE = "https://api.twelvedata.com"

# Lower-cased message fragments by which Twelve Data says "nothing to
# return" for an otherwise valid request (e.g. a date range with no bars,
# sent as code 400 with HTTP status 400). Kept short on purpose: an error
# message that does not clearly say "no data" is treated as a failure.
_NO_DATA_PHRASES: tuple[str, ...] = (
    "no data is available",
)

# Error codes that always mean the call failed, whatever the message says:
# bad or missing key, plan restrictions, rate limit.
_ALWAYS_FAIL_CODES = frozenset({401, 403, 429})


def _is_no_data_error(payload: dict) -> bool:
    """True when an error payload means "no data", not a failed call.

    Code 404 (unknown symbol) is "no data". Otherwise only a message that
    contains one of :data:`_NO_DATA_PHRASES` counts, and never for an
    auth, plan, rate-limit or server-error code. When in doubt, False.
    """
    try:
        code = int(payload.get("code"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        code = None
    if code is None or code in _ALWAYS_FAIL_CODES or code >= 500:
        return False
    if code == 404:
        return True
    message = str(payload.get("message") or "").lower()
    return any(phrase in message for phrase in _NO_DATA_PHRASES)


class TwelveDataProvider(MarketDataProvider):
    """Twelve Data REST API."""

    def __init__(
        self,
        api_key: str | None = None,
        exchange: str = "NSE",
        timeout: float = 10.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("TWELVE_DATA_API_KEY")
        self._exchange = exchange.upper()
        self._timeout = float(timeout)

    @property
    def info(self) -> ProviderInfo:
        caps = (
            ProviderCapability.LAST_PRICE
            | ProviderCapability.QUOTE
            | ProviderCapability.OHLCV_DAILY
            | ProviderCapability.DELAYED
        )
        if self._exchange == "NSE":
            caps |= ProviderCapability.SUPPORTS_NSE
        elif self._exchange == "BSE":
            caps |= ProviderCapability.SUPPORTS_BSE
        return ProviderInfo(
            name="twelvedata",
            description="Twelve Data REST API for global equities.",
            capabilities=caps,
            requires_api_key=True,
            homepage="https://twelvedata.com/",
            notes="Set TWELVE_DATA_API_KEY. Free tier: 800/day, 8/min.",
        )

    def _fetch(self, path: str, params: dict[str, str]) -> dict:
        if not self._api_key:
            raise ProviderError(
                "Twelve Data API key missing. "
                "Set TWELVE_DATA_API_KEY or pass api_key=...",
            )
        params = {**params, "apikey": self._api_key}
        url = f"{_BASE}{path}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=self._timeout) as resp:  # noqa: S310
                body = resp.read().decode("utf-8", errors="replace")
        except HTTPError as e:
            # The same "no data" payload may arrive with an HTTP error
            # status; read it the same way, and raise for anything else.
            if _http_error_payload_is_no_data(e):
                return {}
            raise ProviderError(f"twelvedata HTTP {e.code}") from e
        except (OSError, HTTPException) as e:  # URLError, timeouts, resets, truncated reads
            raise ProviderError(f"twelvedata fetch failed: {e}") from e
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise ProviderError(f"twelvedata non-JSON: {body[:200]}") from e
        if not isinstance(data, dict):
            raise ProviderError(f"twelvedata returned an unexpected body: {body[:200]}")
        if data.get("status") == "error":
            if _is_no_data_error(data):
                # Unknown symbol, or no bars for the requested dates.
                return {}
            code = data.get("code")
            msg = data.get("message", "unknown")
            raise ProviderError(f"twelvedata error {code}: {msg}")
        return data

    def get_quote(self, symbol: str) -> MarketQuote | None:
        data = self._fetch(
            "/quote",
            {"symbol": symbol.upper(), "exchange": self._exchange},
        )
        if not data:
            return None
        try:
            last = float(data.get("close") or 0)
        except (TypeError, ValueError):
            return None
        if last <= 0:
            return None

        return MarketQuote(
            last=last,
            timestamp=_parse_dt(data.get("datetime")) or datetime.now(),
            open=_f(data.get("open")),
            high=_f(data.get("high")),
            low=_f(data.get("low")),
            prev_close=_f(data.get("previous_close")),
            volume=_i(data.get("volume")),
            source="twelvedata",
            is_real_time=False,
        )

    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[OHLCV]:
        td_interval = {"1d": "1day", "1h": "1h", "5m": "5min", "1m": "1min"}.get(
            interval,
        )
        if td_interval is None:
            return []
        data = self._fetch(
            "/time_series",
            {
                "symbol": symbol.upper(),
                "exchange": self._exchange,
                "interval": td_interval,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "outputsize": "5000",
            },
        )
        if data and "values" not in data:
            raise ProviderError(f"twelvedata returned an unexpected history body: {list(data)[:5]}")
        out: list[OHLCV] = []
        for row in data.get("values", []) or []:
            try:
                ts = _parse_dt(row.get("datetime"))
                if ts is None:
                    continue
                out.append(
                    OHLCV(
                        timestamp=ts,
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=int(float(row.get("volume") or 0)),
                    )
                )
            except (KeyError, ValueError):
                continue
        return sorted(out, key=lambda b: b.timestamp)


def _http_error_payload_is_no_data(err: HTTPError) -> bool:
    """True when an HTTP error carries a Twelve Data "no data" payload."""
    if err.code in _ALWAYS_FAIL_CODES or err.code >= 500:
        return False
    try:
        body = err.read().decode("utf-8", errors="replace")
        data = json.loads(body)
    except (OSError, HTTPException, ValueError, AttributeError, TypeError):
        return False
    return (
        isinstance(data, dict)
        and data.get("status") == "error"
        and _is_no_data_error(data)
    )


def _parse_dt(s: object) -> datetime | None:
    if not isinstance(s, str):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _f(x: object) -> float | None:
    try:
        if x is None:
            return None
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _i(x: object) -> int | None:
    try:
        if x is None:
            return None
        return int(float(x))
    except (TypeError, ValueError):
        return None
