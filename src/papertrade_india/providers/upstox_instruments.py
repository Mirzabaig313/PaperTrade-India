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

``UpstoxInstrumentMaster(exchange="BSE")`` reads Upstox's separate BSE
file (``BSE.json.gz``, segment ``BSE_EQ``, cached at
``data/upstox_bse_instruments.json.gz``) under the same rules.

The same file is the source of official listing metadata. Each share
record carries ``trading_symbol``, ``name``, ``isin``, ``lot_size`` (the
exchange market lot: 1 for most shares, large fixed lots for SME
series), ``tick_size`` (in paise) and ``instrument_type`` (the NSE
series or BSE group). :meth:`UpstoxInstrumentMaster.listings` returns
them with the tick in rupees, and :func:`sync_symbols_from_upstox`
merges them into the broker's symbol master.

Usage::

    master = UpstoxInstrumentMaster()
    provider = UpstoxProvider(resolve=master.resolve)   # any NSE symbol

    sync_symbols_from_upstox(broker, exchange="NSE")    # official lots

No network happens until the first :meth:`resolve` / :meth:`listings`
call.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import os
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from typing import Any

from ..domain.models import Exchange
from ..infrastructure.symbols import SymbolMaster, SymbolRecord, SymbolSyncResult
from .base import ProviderError

logger = logging.getLogger(__name__)

_NSE_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
_BSE_URL = "https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz"
_DEFAULT_CACHE = Path("data/upstox_nse_instruments.json.gz")
_DEFAULT_BSE_CACHE = Path("data/upstox_bse_instruments.json.gz")


@dataclass(frozen=True)
class _Venue:
    url: str
    cache: Path
    segment: str
    # ``instrument_type`` values the price resolver indexes. NSE keeps
    # its original EQ-only index; BSE's types are trading groups.
    resolve_types: frozenset[str | None]
    # ``instrument_type`` values whose rows are shares for the symbol
    # master. NSE: the series (EQ, BE/BZ trade-to-trade, SM/ST/SZ SME).
    # BSE: the equity groups, including the SME groups M/MT/MS/TS. Debt,
    # government securities, ETFs, REIT/InvIT units and rights
    # entitlements are left out; the symbol of a debt line can repeat an
    # equity symbol, which is why an allowlist is used.
    listing_types: frozenset[str]


_NSE_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST", "SZ"})
_BSE_GROUPS = frozenset(
    {"A", "B", "T", "X", "XT", "Z", "ZP", "P", "M", "MT", "MS", "TS"},
)
_VENUES = {
    "NSE": _Venue(_NSE_URL, _DEFAULT_CACHE, "NSE_EQ",
                  frozenset({None, "EQ"}), _NSE_SERIES),
    "BSE": _Venue(_BSE_URL, _DEFAULT_BSE_CACHE, "BSE_EQ",
                  frozenset(_BSE_GROUPS), _BSE_GROUPS),
}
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


@dataclass(frozen=True)
class InstrumentListing:
    """One share listing from the Upstox exchange file.

    ``lot_size`` is the exchange market lot (1 for most shares, large
    fixed lots for SME series); ``tick_size`` is in rupees (the file
    carries paise). Either is ``None`` when the record lacks a valid
    value. ``series`` is the record's ``instrument_type``: the NSE series
    or the BSE group.
    """

    symbol: str
    exchange: str
    series: str
    instrument_key: str | None
    name: str | None
    isin: str | None
    lot_size: int | None
    tick_size: float | None

    def to_symbol_record(self) -> SymbolRecord:
        return SymbolRecord(
            symbol=self.symbol, name=self.name, isin=self.isin,
            lot_size=self.lot_size, tick_size=self.tick_size,
        )


class UpstoxInstrumentMaster:
    """Lazy, cached symbol → instrument_key resolver and listing source
    for NSE or BSE equities.

    Parameters
    ----------
    cache_path:
        Where to cache the downloaded ``.json.gz``. Defaults to
        ``data/upstox_nse_instruments.json.gz`` (NSE) or
        ``data/upstox_bse_instruments.json.gz`` (BSE).
    ttl_seconds:
        Re-download when the cache is older than this. Default 1 day.
    records:
        Inject a pre-parsed records list (for tests) — skips all I/O.
    url:
        Override the source URL. Defaults to the exchange's Upstox file.
    clock:
        Wall-clock time source (epoch seconds), compared against the
        cache file's mtime. Defaults to :func:`time.time`; inject a fake
        in tests to step past the TTL without sleeping.
    exchange:
        ``"NSE"`` (default) or ``"BSE"``. Picks the file, the cache path
        and the segment (``NSE_EQ`` / ``BSE_EQ``) this master reads.
    """

    def __init__(
        self,
        cache_path: Path | str | None = None,
        ttl_seconds: int = 86_400,
        records: list[dict] | None = None,
        url: str | None = None,
        clock: Callable[[], float] = time.time,
        exchange: str = "NSE",
    ) -> None:
        venue_name = str(getattr(exchange, "value", exchange)).upper()
        if venue_name not in _VENUES:
            raise ValueError(
                f"Upstox instrument master supports NSE or BSE, got {exchange!r}",
            )
        self._exchange = venue_name
        self._venue = _VENUES[venue_name]
        self._cache_path = Path(cache_path) if cache_path else self._venue.cache
        self._ttl = int(ttl_seconds)
        self._url = url or self._venue.url
        self._injected = records
        self._clock = clock
        self._index: dict[str, str] | None = None
        self._listings: list[InstrumentListing] = []
        # When the in-memory index is due a refresh (epoch seconds).
        self._refresh_at = float("inf")
        if records is not None:
            self._index = self._build_index(records)
            self._listings = self._build_listings(records)

    # ── Public API ────────────────────────────────────────────────────

    @property
    def exchange(self) -> str:
        """``"NSE"`` or ``"BSE"``."""
        return self._exchange

    def resolve(self, symbol: str, segment: str | None = None) -> str | None:
        """Return the ``instrument_key`` for ``symbol``.

        ``segment`` defaults to this master's own (``NSE_EQ`` or
        ``BSE_EQ``); any other segment resolves to ``None``.
        """
        if segment is not None and segment != self._venue.segment:
            return None  # this master only indexes its own equity segment
        return self._get_index().get(symbol.upper())

    def symbols(self) -> list[str]:
        """All equity trading symbols the resolver knows (sorted)."""
        return sorted(self._get_index())

    def listings(self) -> list[InstrumentListing]:
        """Share listings with name, ISIN, lot and tick, one per symbol.

        Covers every share series in :data:`_VENUES` (for NSE that
        includes the SME series the price resolver does not index).
        Loads, caches and refreshes exactly like :meth:`resolve`, and
        raises :class:`ProviderError` when no usable master is available.
        """
        self._get_index()
        return list(self._listings)

    # ── Internals ─────────────────────────────────────────────────────

    def _get_index(self) -> dict[str, str]:
        if self._index is None:
            self._index, self._listings, as_of = self._load_index()
            self._refresh_at = as_of + self._ttl
        elif self._injected is None and self._clock() > self._refresh_at:
            self._refresh()
        return self._index

    def _refresh(self) -> None:
        """Rebuild an expired index, keeping the last good one on failure."""
        try:
            index, listings, as_of = self._load_index()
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
        self._listings = listings
        self._refresh_at = as_of + self._ttl

    def _build_index(self, records: list[dict]) -> dict[str, str]:
        index: dict[str, str] = {}
        venue = self._venue
        for rec in records:
            if not isinstance(rec, dict) or rec.get("segment") != venue.segment:
                continue
            if rec.get("instrument_type") not in venue.resolve_types:
                continue
            sym = rec.get("trading_symbol") or rec.get("tradingsymbol")
            key = rec.get("instrument_key")
            if sym and key:
                index[sym.upper()] = key
        logger.info("Upstox instrument index: %d %s equities",
                    len(index), self._exchange)
        return index

    def _build_listings(self, records: list[dict]) -> list[InstrumentListing]:
        """Share rows of this venue, first record per symbol kept."""
        venue = self._venue
        out: dict[str, InstrumentListing] = {}
        for rec in records:
            if not isinstance(rec, dict) or rec.get("segment") != venue.segment:
                continue
            series = rec.get("instrument_type")
            if series not in venue.listing_types:
                continue
            sym = rec.get("trading_symbol") or rec.get("tradingsymbol")
            if not isinstance(sym, str) or not sym.strip():
                continue
            sym = sym.strip().upper()
            if sym in out:
                continue
            out[sym] = InstrumentListing(
                symbol=sym,
                exchange=self._exchange,
                series=series,
                instrument_key=_text(rec.get("instrument_key")),
                name=_text(rec.get("name")),
                isin=_text(rec.get("isin")),
                lot_size=_lot(rec.get("lot_size")),
                tick_size=_tick_rupees(rec.get("tick_size")),
            )
        return list(out.values())

    def _load_index(
        self,
    ) -> tuple[dict[str, str], list[InstrumentListing], float]:
        """Return ``(index, listings, as_of)``, never with an empty index.

        ``as_of`` is when the data was fetched: the cache file's mtime when
        read from disk, otherwise now. Expiry is anchored on it so an index
        built from a nearly-stale cache file is not kept for a second TTL.

        A download is validated before it is written to disk; one that is
        unparseable or holds no equities of this exchange raises
        :class:`ProviderError` and leaves any existing cache file untouched.
        """
        cached = self._read_cache()
        if cached is not None:
            raw, mtime = cached
            try:
                index, listings = self._index_from_raw(raw)
            except (ProviderError, *_DECODE_ERRORS) as e:
                # Cache is truncated/corrupt (e.g. crash mid-write) or
                # empty — discard it and re-download rather than wedging
                # resolve().
                logger.warning("Unusable instrument cache (%s); re-downloading", e)
            else:
                return index, listings, mtime
        raw = self._download()
        try:
            index, listings = self._index_from_raw(raw)
        except _DECODE_ERRORS as e:
            raise ProviderError(f"instrument master download is not valid: {e}") from e
        self._write_cache(raw)
        return index, listings, self._clock()

    def _index_from_raw(
        self, raw: bytes,
    ) -> tuple[dict[str, str], list[InstrumentListing]]:
        """Decode a gzipped master and index it; raise if it holds nothing."""
        records = self._decode(raw)
        if not isinstance(records, list):
            raise ProviderError(
                f"instrument master is not a list of records "
                f"(got {type(records).__name__})",
            )
        index = self._build_index(records)
        if not index:
            raise ProviderError(
                f"instrument master holds no {self._exchange} equities",
            )
        return index, self._build_listings(records)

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
        logger.info("Downloading Upstox %s instrument master from %s",
                    self._exchange, self._url)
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


def _text(v: object) -> str | None:
    if not isinstance(v, str):
        return None
    return v.strip() or None


def _lot(v: object) -> int | None:
    """A whole lot of at least one, else ``None``."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 1 else None
    if isinstance(v, float) and v.is_integer() and v >= 1:
        return int(v)
    return None


def _tick_rupees(v: object) -> float | None:
    """The file's tick (paise) in rupees, else ``None``.

    Upstox publishes ``tick_size`` in paise: RELIANCE carries 10.0 on NSE
    (₹0.10) and 5.0 on BSE (₹0.05). Converted with :class:`Decimal` so
    5 paise is exactly the float ``0.05``.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    return float(Decimal(str(v)) / 100)


def sync_symbols_from_upstox(
    target: Any,
    exchange: str = "NSE",
    *,
    instruments: UpstoxInstrumentMaster | None = None,
    symbol_master: SymbolMaster | None = None,
) -> SymbolSyncResult:
    """Load official names, ISINs, lot and tick sizes into the symbol master.

    ``target`` is an :class:`~papertrade_india.IndiaPaperBroker` (its
    ``persistence`` and ``symbol_master`` are used) or a bare
    :class:`~papertrade_india.infrastructure.persistence.Persistence`.
    ``exchange`` is ``"NSE"`` or ``"BSE"``; ``instruments`` defaults to
    ``UpstoxInstrumentMaster(exchange=exchange)``, which downloads the
    public Upstox file (no credentials) or reuses its day-old cache.

    The listings are fetched before the write transaction opens, so a
    slow or failed download never holds the database lock; a failure
    raises :class:`ProviderError` and writes nothing. The merge then runs
    in one transaction with the rules of :meth:`SymbolMaster.sync`: it
    is idempotent, keeps a delisted symbol delisted, never replaces a
    stored value with a missing one, and never delists. Returns the
    added / updated / unchanged / skipped counts.

    Example::

        from papertrade_india.providers.upstox_instruments import (
            sync_symbols_from_upstox,
        )
        result = sync_symbols_from_upstox(broker, exchange="NSE")
    """
    venue = Exchange(str(getattr(exchange, "value", exchange)).upper())
    if instruments is None:
        instruments = UpstoxInstrumentMaster(exchange=venue.value)
    elif instruments.exchange != venue.value:
        raise ValueError(
            f"instrument master is for {instruments.exchange}, "
            f"not {venue.value}",
        )
    records = [listing.to_symbol_record() for listing in instruments.listings()]

    persistence = getattr(target, "persistence", target)
    master = symbol_master or getattr(target, "symbol_master", None) or SymbolMaster()
    with persistence.transaction() as conn:
        result = master.sync(conn, venue, records)
    logger.info(
        "Symbol master sync (%s): %d added, %d updated, %d unchanged, "
        "%d skipped", venue.value, result.added, result.updated,
        result.unchanged, result.skipped,
    )
    return result


__all__ = [
    "InstrumentListing",
    "UpstoxInstrumentMaster",
    "sync_symbols_from_upstox",
]
