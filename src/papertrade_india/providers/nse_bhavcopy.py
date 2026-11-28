"""NSE Bhavcopy provider — official EOD daily-bar source.

The bhavcopy is NSE's official end-of-day CSV with every traded symbol's
OHLCV. We fetch it once per trading date and cache the parse so repeat
quotes for that date are O(1).

URL pattern (current NSE archive layout, 2024+):
    https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_<DDMMYYYY>.csv

NSE rate-limits and occasionally requires a cookie; this provider keeps
its surface narrow (single-day fetch, in-memory cache) and lets the
circuit breaker handle hostile responses.

Missing versus failed: an HTTP 404 means the dated archive does not
exist (weekend, holiday, not yet published) and is an empty result, so
quotes walk back a day and history skips the date. Every other failure
(network error, timeout, 5xx, 403/429 blocks) raises
:class:`ProviderError` straight away, without walking back, so a circuit
breaker can count it and a timeout on today's file never silently serves
an older close. So does an HTTP 200 whose body is not the bhavcopy CSV
(for example an HTML block page); it is never cached.

Real-time? No — the bhavcopy is published after the session closes.
``MarketQuote.is_real_time`` is ``False`` and ``is_stale`` semantics in
the broker treat it as cache-grade.
"""

from __future__ import annotations

import csv
import io
import logging
import urllib.request
from datetime import date, datetime, timedelta
from http.client import HTTPException
from threading import RLock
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

_BHAVCOPY_URL = (
    "https://nsearchives.nseindia.com/products/content/"
    "sec_bhavdata_full_{ddmmyyyy}.csv"
)

# NSE's archive blocks default urllib UA; mimic a browser to get past
# the gate without dragging in ``requests`` as a hard dep.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}


class _ArchiveMissingError(ProviderError):
    """The dated bhavcopy does not exist (HTTP 404): an empty result.

    Private to this module. Callers here catch it and move on; anything
    else derived from :class:`ProviderError` is a real transport failure
    and propagates.
    """


class NSEBhavcopyProvider(MarketDataProvider):
    """Read EOD prices from the official NSE bhavcopy.

    Parameters
    ----------
    timeout:
        HTTP timeout in seconds. Default 10.
    max_lookback_days:
        How many trading days back to walk when today's bhavcopy isn't
        published yet (weekend, holiday, before EOD). Default 7.
    """

    def __init__(
        self,
        timeout: float = 10.0,
        max_lookback_days: int = 7,
    ) -> None:
        self._timeout = float(timeout)
        self._max_lookback = int(max_lookback_days)
        self._cache: dict[date, dict[str, dict[str, float | int]]] = {}
        self._lock = RLock()

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="nse-bhavcopy",
            description="Official NSE EOD bhavcopy CSV.",
            capabilities=(
                ProviderCapability.LAST_PRICE
                | ProviderCapability.OHLCV_DAILY
                | ProviderCapability.SUPPORTS_NSE
                | ProviderCapability.DELAYED
            ),
            requires_api_key=False,
            homepage="https://www.nseindia.com/all-reports",
            notes="Published after market close. Authoritative EOD data.",
        )

    # ── Quote/history ─────────────────────────────────────────────────

    def get_quote(self, symbol: str) -> MarketQuote | None:
        for days_back in range(self._max_lookback):
            d = date.today() - timedelta(days=days_back)
            try:
                table = self._load(d)
            except _ArchiveMissingError:
                # The dated copy doesn't exist (weekend/holiday) — try earlier.
                continue
            row = table.get(symbol.upper())
            if row is None:
                continue
            return MarketQuote(
                last=float(row["close"]),
                timestamp=datetime.combine(d, datetime.min.time()),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                prev_close=float(row.get("prev_close") or 0) or None,
                volume=int(row.get("volume") or 0) or None,
                source="nse-bhavcopy",
                is_real_time=False,
            )
        return None

    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[OHLCV]:
        """Daily bars for ``symbol`` from one bhavcopy per date in the range.

        Dates whose archive is missing (404) are skipped. Any other
        failure raises :class:`ProviderError` and the partial series is
        discarded, because a silently short history is worse than none.
        Every date fetched before the failure stays in the per-date
        cache, so a retry downloads only the dates not yet fetched.
        """
        if interval != "1d":
            return []
        out: list[OHLCV] = []
        d = start
        while d <= end:
            try:
                table = self._load(d)
            except _ArchiveMissingError:
                d += timedelta(days=1)
                continue
            row = table.get(symbol.upper())
            if row is not None:
                out.append(
                    OHLCV(
                        timestamp=datetime.combine(d, datetime.min.time()),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=int(row.get("volume") or 0),
                    )
                )
            d += timedelta(days=1)
        return out

    # ── Internals ─────────────────────────────────────────────────────

    def _load(self, d: date) -> dict[str, dict[str, float | int]]:
        with self._lock:
            cached = self._cache.get(d)
            if cached is not None:
                return cached
        url = _BHAVCOPY_URL.format(ddmmyyyy=d.strftime("%d%m%Y"))
        body = self._fetch(url)
        table = self._parse(body)
        with self._lock:
            self._cache[d] = table
        return table

    def _fetch(self, url: str) -> str:
        req = urllib.request.Request(url, headers=_HEADERS)  # noqa: S310 — fixed host
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310
                return resp.read().decode("utf-8", errors="replace")
        except HTTPError as e:
            if e.code == 404:
                raise _ArchiveMissingError(f"NSE bhavcopy not published: {url}") from e
            raise ProviderError(f"NSE bhavcopy HTTP {e.code}: {url}") from e
        except (OSError, HTTPException) as e:  # URLError, timeouts, resets, truncated reads
            raise ProviderError(f"NSE bhavcopy fetch failed: {e}") from e

    @staticmethod
    def _parse(body: str) -> dict[str, dict[str, float | int]]:
        """Parse the NSE bhavcopy CSV into a ``{symbol: row}`` map.

        The columns are space-padded (``" SYMBOL"``) and named in upper
        case in the canonical layout. We only keep the EQ series rows.

        Raises :class:`ProviderError` when the header row lacks the
        columns needed (a symbol and a close), which is what a block page
        or other non-CSV body served with HTTP 200 looks like. A valid
        header with no rows is an empty table.
        """
        out: dict[str, dict[str, float | int]] = {}
        reader = csv.DictReader(io.StringIO(body.lstrip("\ufeff")))
        header = {(name or "").strip().upper() for name in (reader.fieldnames or [])}
        if "SYMBOL" not in header or not header & {"CLOSE_PRICE", "CLOSE"}:
            raise ProviderError(
                f"NSE bhavcopy returned an unexpected body: {body[:80]!r}",
            )
        for raw in reader:
            row = {k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items()}
            series = (row.get("SERIES") or "").upper()
            if series and series != "EQ":
                continue
            symbol = (row.get("SYMBOL") or "").upper()
            if not symbol:
                continue
            try:
                close = float(row.get("CLOSE_PRICE") or row.get("CLOSE") or 0.0)
                if close <= 0:
                    continue
                out[symbol] = {
                    "open": float(row.get("OPEN_PRICE") or row.get("OPEN") or 0.0),
                    "high": float(row.get("HIGH_PRICE") or row.get("HIGH") or 0.0),
                    "low": float(row.get("LOW_PRICE") or row.get("LOW") or 0.0),
                    "close": close,
                    "prev_close": float(row.get("PREV_CLOSE") or 0.0),
                    "volume": int(float(row.get("TTL_TRD_QNTY") or row.get("VOLUME") or 0)),
                }
            except (TypeError, ValueError):
                continue
        return out
