"""Upstox instrument-master resolver.

Turns a trading symbol (``"RELIANCE"``) into an Upstox
``instrument_key`` (``"NSE_EQ|INE002A01018"``) by downloading Upstox's
public NSE instrument file once and caching it locally. This is what
lets :class:`~papertrade_india.providers.UpstoxProvider` price *any* NSE
symbol without a hand-maintained map.

The master is a ~2 MB gzipped JSON of ~96k instruments; we keep only the
equity (``segment == "NSE_EQ"``) ``trading_symbol → instrument_key``
mapping in memory. The raw file is cached on disk with a TTL (default 1
day) since instruments change rarely. The in-memory index honours the
same TTL, so a long-running process picks up new listings; if a refresh
fails, the last good index stays in service and the refresh is retried
after a short back-off. A download is written to the disk cache only
after it decodes to a list holding at least one NSE equity, so an empty
or broken download never replaces a good cache file.

Usage::

    master = UpstoxInstrumentMaster()
    provider = UpstoxProvider(resolve=master.resolve)   # any NSE symbol

No network happens until the first :meth:`resolve` call.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path

from .base import ProviderError

logger = logging.getLogger(__name__)

_NSE_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
_DEFAULT_CACHE = Path("data/upstox_nse_instruments.json.gz")
# Cloudflare bans the default Python-urllib UA (see UpstoxProvider).
_UA = "papertrade-india/0.1 (+https://github.com/Mirzabaig313/papertrade-india)"
# Guards against a compromised/swapped endpoint sending a huge payload
# (decompression bomb / OOM). The real NSE file is ~2.3 MB gzipped.
_MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024      # 64 MB compressed ceiling
_MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MB decompressed ceiling
# After a failed refresh, wait this long before trying again. Without it
# every resolve() would retry a download with a 60 s timeout.
_REFRESH_RETRY_SECONDS = 300.0
# A corrupt/truncated gzip or JSON payload (from disk or the wire).
_DECODE_ERRORS = (
    gzip.BadGzipFile, EOFError, OSError, json.JSONDecodeError, UnicodeDecodeError,
)


class UpstoxInstrumentMaster:
    """Lazy, cached symbol → instrument_key resolver for NSE equities.

    Parameters
    ----------
    cache_path:
        Where to cache the downloaded ``.json.gz``. Defaults to
        ``data/upstox_nse_instruments.json.gz``.
    ttl_seconds:
        Re-download when the cache is older than this. Default 1 day.
    records:
        Inject a pre-parsed records list (for tests) — skips all I/O.
    url:
        Override the source URL.
    clock:
        Wall-clock time source (epoch seconds), compared against the
        cache file's mtime. Defaults to :func:`time.time`; inject a fake
        in tests to step past the TTL without sleeping.
    """

    def __init__(
        self,
        cache_path: Path | str | None = None,
        ttl_seconds: int = 86_400,
        records: list[dict] | None = None,
        url: str = _NSE_URL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cache_path = Path(cache_path) if cache_path else _DEFAULT_CACHE
        self._ttl = int(ttl_seconds)
        self._url = url
        self._injected = records
        self._clock = clock
        self._index: dict[str, str] | None = None
        # When the in-memory index is due a refresh (epoch seconds).
        self._refresh_at = float("inf")
        if records is not None:
            self._index = self._build_index(records)

    # ── Public API ────────────────────────────────────────────────────

    def resolve(self, symbol: str, segment: str = "NSE_EQ") -> str | None:
        """Return the ``instrument_key`` for ``symbol`` (NSE equity)."""
        if segment != "NSE_EQ":
            return None  # this master only indexes NSE equities
        return self._get_index().get(symbol.upper())

    def symbols(self) -> list[str]:
        """All known NSE equity trading symbols (sorted)."""
        return sorted(self._get_index())

    # ── Internals ─────────────────────────────────────────────────────

    def _get_index(self) -> dict[str, str]:
        if self._index is None:
            self._index, as_of = self._load_index()
            self._refresh_at = as_of + self._ttl
        elif self._injected is None and self._clock() > self._refresh_at:
            self._refresh()
        return self._index

    def _refresh(self) -> None:
        """Rebuild an expired index, keeping the last good one on failure."""
        try:
            index, as_of = self._load_index()
        except (ProviderError, *_DECODE_ERRORS) as e:
            # Includes an empty master, which is a broken upstream rather
            # than a market with no listings: don't lose every symbol.
            logger.warning(
                "Upstox instrument refresh failed (%s); keeping the last "
                "good index, retrying in %.0fs", e, _REFRESH_RETRY_SECONDS,
            )
            self._refresh_at = self._clock() + _REFRESH_RETRY_SECONDS
            return
        self._index = index
        self._refresh_at = as_of + self._ttl

    @staticmethod
    def _build_index(records: list[dict]) -> dict[str, str]:
        index: dict[str, str] = {}
        for rec in records:
            if not isinstance(rec, dict) or rec.get("segment") != "NSE_EQ":
                continue
            if rec.get("instrument_type") not in (None, "EQ"):
                continue
            sym = rec.get("trading_symbol") or rec.get("tradingsymbol")
            key = rec.get("instrument_key")
            if sym and key:
                index[sym.upper()] = key
        logger.info("Upstox instrument index: %d NSE equities", len(index))
        return index

    def _load_index(self) -> tuple[dict[str, str], float]:
        """Return ``(index, as_of)``, never with an empty index.

        ``as_of`` is when the data was fetched: the cache file's mtime when
        read from disk, otherwise now. Expiry is anchored on it so an index
        built from a nearly-stale cache file is not kept for a second TTL.

        A download is validated before it is written to disk; one that is
        unparseable or holds no NSE equities raises :class:`ProviderError`
        and leaves any existing cache file untouched.
        """
        cached = self._read_cache()
        if cached is not None:
            raw, mtime = cached
            try:
                index = self._index_from_raw(raw)
            except (ProviderError, *_DECODE_ERRORS) as e:
                # Cache is truncated/corrupt (e.g. crash mid-write) or
                # empty — discard it and re-download rather than wedging
                # resolve().
                logger.warning("Unusable instrument cache (%s); re-downloading", e)
            else:
                return index, mtime
        raw = self._download()
        try:
            index = self._index_from_raw(raw)
        except _DECODE_ERRORS as e:
            raise ProviderError(f"instrument master download is not valid: {e}") from e
        self._write_cache(raw)
        return index, self._clock()

    def _index_from_raw(self, raw: bytes) -> dict[str, str]:
        """Decode a gzipped master and index it; raise if it holds nothing."""
        records = self._decode(raw)
        if not isinstance(records, list):
            raise ProviderError(
                f"instrument master is not a list of records "
                f"(got {type(records).__name__})",
            )
        index = self._build_index(records)
        if not index:
            raise ProviderError("instrument master holds no NSE equities")
        return index

    @staticmethod
    def _decode(raw: bytes) -> list[dict]:
        data = gzip.decompress(raw)
        if len(data) > _MAX_DECOMPRESSED_BYTES:
            raise ProviderError("instrument master exceeds size limit")
        return json.loads(data)

    def _read_cache(self) -> tuple[bytes, float] | None:
        """Return ``(raw, mtime)`` for a fresh cache file, else ``None``."""
        p = self._cache_path
        if not p.exists():
            return None
        mtime = p.stat().st_mtime
        age = self._clock() - mtime
        if age > self._ttl:
            logger.info("Upstox instrument cache stale (%.0fs), refreshing", age)
            return None
        return p.read_bytes(), mtime

    def _write_cache(self, raw: bytes) -> None:
        # Atomic write: temp file in the same dir + os.replace, so a
        # crash mid-write never leaves a truncated cache behind.
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(self._cache_path.suffix + f".tmp.{os.getpid()}")
            tmp.write_bytes(raw)
            os.replace(tmp, self._cache_path)
        except OSError as e:  # cache is best-effort
            logger.warning("Could not write instrument cache: %s", e)

    def _download(self) -> bytes:
        logger.info("Downloading Upstox NSE instrument master from %s", self._url)
        req = urllib.request.Request(  # noqa: S310
            self._url, headers={"User-Agent": _UA, "Accept-Encoding": "gzip"}
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                raw = resp.read(_MAX_DOWNLOAD_BYTES + 1)
        except (OSError, HTTPException) as e:  # URLError, timeouts, resets, truncated reads
            # Surface as ProviderError so the price-feed chain treats it
            # as a provider outage (→ falls back to the next provider,
            # and it's logged) rather than a silent "unknown symbol".
            raise ProviderError(f"instrument master download failed: {e}") from e
        if len(raw) > _MAX_DOWNLOAD_BYTES:
            raise ProviderError("instrument master exceeds download size limit")
        return raw


__all__ = ["UpstoxInstrumentMaster"]
