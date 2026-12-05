"""Symbol master.

Tracks tradeable NSE/BSE symbols with optional metadata: long name,
exchange, lot size, ISIN, and a delisting timestamp. Two modes:

1. **Lenient (default)**: an unknown symbol is accepted; orders for
   symbols marked delisted are rejected with ``SymbolDelisted``. This is
   the right default for a paper broker — a user typing
   ``broker.buy("RELIANCE", 5)`` shouldn't have to seed a CSV first.
2. **Strict** (``strict=True`` on ``SymbolMaster``): unknown symbols
   are rejected with ``SymbolNotFound``. Use this for production-style
   deployments where you want every symbol audited.

The master is account-scope-free — symbols are global to a database
file. A sample seed CSV ships in ``data/nse_universe_sample.csv`` with
~30 of the largest Indian companies; it is not an exchange master.

Official lot and tick sizes come from the exchange instrument master:
:meth:`SymbolMaster.sync` merges plain :class:`SymbolRecord` rows, and
``papertrade_india.providers.upstox_instruments.sync_symbols_from_upstox``
(or ``papertrade-india sync-symbols``) feeds it the Upstox NSE or BSE
file. The sync lives in ``providers/`` because this layer must not
depend on a data source.
"""

from __future__ import annotations

import csv
import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..domain.exceptions import SymbolDelisted, SymbolNotFound
from ..domain.models import Exchange
from .market_hours import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols (
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL CHECK(exchange IN ('NSE','BSE')),
    name TEXT,
    isin TEXT,
    lot_size INTEGER NOT NULL DEFAULT 1 CHECK(lot_size >= 1),
    delisted_at TEXT,
    added_at TEXT NOT NULL,
    tick_size REAL,
    daily_band_pct REAL,
    PRIMARY KEY (symbol, exchange)
);

CREATE INDEX IF NOT EXISTS idx_symbols_delisted
    ON symbols(delisted_at);
"""


@dataclass(frozen=True)
class SymbolEntry:
    symbol: str
    exchange: Exchange
    name: str | None
    isin: str | None
    lot_size: int
    delisted_at: datetime | None
    # Microstructure metadata. ``None`` = "use MicrostructureConfig
    # defaults" (broker-wide ₹0.05 tick, ±20% band by default).
    tick_size: float | None = None
    daily_band_pct: float | None = None


@dataclass(frozen=True)
class SymbolRecord:
    """One listing from an exchange instrument master, as plain data.

    Input to :meth:`SymbolMaster.sync`. ``None`` means "the source did
    not supply this field": the sync keeps whatever is already stored.
    ``tick_size`` is in rupees.
    """

    symbol: str
    name: str | None = None
    isin: str | None = None
    lot_size: int | None = None
    tick_size: float | None = None


@dataclass(frozen=True)
class SymbolSyncResult:
    """Row counts from :meth:`SymbolMaster.sync`.

    ``skipped`` counts records that could not be used: a blank symbol, a
    repeat of a symbol already seen in the same sync, or a symbol new to
    the master whose record has no valid lot size.
    """

    exchange: Exchange
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0


class SymbolMaster:
    """Symbol master backed by the broker's SQLite file.

    Methods are designed to be called inside an open transaction (for
    writes) or a read context (for queries). The broker holds a single
    instance and threads its own connection in.
    """

    def __init__(self, strict: bool = False) -> None:
        self.strict = strict

    # ── Reads ──────────────────────────────────────────────────────────

    def get(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        exchange: Exchange,
    ) -> SymbolEntry | None:
        symbol = normalize_symbol(symbol)
        row = conn.execute(
            "SELECT symbol, exchange, name, isin, lot_size, delisted_at, "
            "tick_size, daily_band_pct "
            "FROM symbols WHERE symbol = ? AND exchange = ?",
            (symbol, exchange.value),
        ).fetchone()
        if row is None:
            return None
        return SymbolEntry(
            symbol=row["symbol"],
            exchange=Exchange(row["exchange"]),
            name=row["name"],
            isin=row["isin"],
            lot_size=row["lot_size"],
            delisted_at=(
                datetime.fromisoformat(row["delisted_at"])
                if row["delisted_at"] else None
            ),
            tick_size=row["tick_size"],
            daily_band_pct=row["daily_band_pct"],
        )

    def list_all(
        self,
        conn: sqlite3.Connection,
        include_delisted: bool = False,
    ) -> list[SymbolEntry]:
        if include_delisted:
            rows = conn.execute(
                "SELECT symbol, exchange, name, isin, lot_size, delisted_at, "
                "tick_size, daily_band_pct "
                "FROM symbols ORDER BY exchange, symbol"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT symbol, exchange, name, isin, lot_size, delisted_at, "
                "tick_size, daily_band_pct "
                "FROM symbols WHERE delisted_at IS NULL "
                "ORDER BY exchange, symbol"
            ).fetchall()
        return [
            SymbolEntry(
                symbol=r["symbol"],
                exchange=Exchange(r["exchange"]),
                name=r["name"],
                isin=r["isin"],
                lot_size=r["lot_size"],
                delisted_at=(
                    datetime.fromisoformat(r["delisted_at"])
                    if r["delisted_at"] else None
                ),
                tick_size=r["tick_size"],
                daily_band_pct=r["daily_band_pct"],
            )
            for r in rows
        ]

    # ── Writes ─────────────────────────────────────────────────────────

    def upsert(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        exchange: Exchange,
        name: str | None = None,
        isin: str | None = None,
        lot_size: int = 1,
        tick_size: float | None = None,
        daily_band_pct: float | None = None,
    ) -> None:
        """Insert or update a symbol. Clears any delisted_at flag.

        ``tick_size`` and ``daily_band_pct`` may be ``None`` — that's
        the signal to fall back to the broker's
        :class:`MicrostructureConfig` defaults at validate time.
        """
        symbol = normalize_symbol(symbol)
        now = datetime.now(IST).isoformat()
        conn.execute(
            "INSERT INTO symbols (symbol, exchange, name, isin, "
            "lot_size, delisted_at, added_at, tick_size, daily_band_pct) "
            "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?) "
            "ON CONFLICT(symbol, exchange) DO UPDATE SET "
            "name = excluded.name, isin = excluded.isin, "
            "lot_size = excluded.lot_size, delisted_at = NULL, "
            "tick_size = excluded.tick_size, "
            "daily_band_pct = excluded.daily_band_pct",
            (
                symbol, exchange.value, name, isin, lot_size, now,
                tick_size, daily_band_pct,
            ),
        )

    def delist(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        exchange: Exchange,
        when: datetime | None = None,
    ) -> bool:
        """Mark a symbol delisted. Returns True if a row was updated."""
        symbol = normalize_symbol(symbol)
        ts = (when or datetime.now(IST)).isoformat()
        cur = conn.execute(
            "UPDATE symbols SET delisted_at = ? "
            "WHERE symbol = ? AND exchange = ? AND delisted_at IS NULL",
            (ts, symbol, exchange.value),
        )
        return cur.rowcount > 0

    def relist(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        exchange: Exchange,
    ) -> bool:
        """Clear the delisted flag. Returns True if a row was updated."""
        symbol = normalize_symbol(symbol)
        cur = conn.execute(
            "UPDATE symbols SET delisted_at = NULL "
            "WHERE symbol = ? AND exchange = ? AND delisted_at IS NOT NULL",
            (symbol, exchange.value),
        )
        return cur.rowcount > 0

    def load_csv(
        self,
        conn: sqlite3.Connection,
        csv_path: Path,
        exchange: Exchange,
        *,
        overwrite: bool = True,
    ) -> int:
        """Bulk-load from a CSV with columns:
        ``symbol[, name, isin, lot_size, tick_size, daily_band_pct]``.

        Returns the count of rows written. Missing columns fall back
        to defaults (lot=1, tick/band=NULL → broker config).

        ``overwrite=True`` (the default) upserts every row, which also
        clears a delisting. ``overwrite=False`` only adds symbols the
        master does not have yet and leaves existing rows untouched, so a
        sample file cannot undo official data loaded by a sync or a
        delisting recorded later.
        """
        n = 0
        with open(csv_path, newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None or "symbol" not in reader.fieldnames:
                raise ValueError(
                    f"CSV must have a 'symbol' column. Got: {reader.fieldnames}"
                )
            for row in reader:
                sym = normalize_symbol(row.get("symbol") or "")
                if not sym:
                    continue
                if not overwrite and self.get(conn, sym, exchange) is not None:
                    continue
                self.upsert(
                    conn,
                    symbol=sym,
                    exchange=exchange,
                    name=(row.get("name") or "").strip() or None,
                    isin=(row.get("isin") or "").strip() or None,
                    lot_size=int(row.get("lot_size") or 1),
                    tick_size=_parse_optional_float(row.get("tick_size")),
                    daily_band_pct=_parse_optional_float(
                        row.get("daily_band_pct"),
                    ),
                )
                n += 1
        return n

    def sync(
        self,
        conn: sqlite3.Connection,
        exchange: Exchange,
        records: Iterable[SymbolRecord],
    ) -> SymbolSyncResult:
        """Merge exchange instrument-master listings into the master.

        Call inside one open write transaction (the broker's
        ``persistence.transaction()``); nothing here commits, so a failure
        part-way leaves the master as it was.

        Per record, for ``(symbol, exchange)``:

        - **New symbol**: inserted with the supplied name, ISIN, lot and
          tick. A record without a valid lot size is skipped rather than
          inserted with an invented lot of one.
        - **Known symbol**: each supplied field replaces the stored one;
          a field the record does not supply (``None``) keeps the stored
          value. ``delisted_at``, ``added_at`` and ``daily_band_pct`` are
          never touched, so a delisted symbol stays delisted.
        - A row whose merged values equal the stored ones is not written
          and counts as unchanged, so running the same sync twice changes
          nothing.

        Symbols are normalized with :func:`normalize_symbol`; a lot below
        one, a non-integer lot, or a non-positive tick counts as not
        supplied. Symbols absent from ``records`` are left alone (the sync
        never delists).
        """
        existing = {
            r["symbol"]: r
            for r in conn.execute(
                "SELECT symbol, name, isin, lot_size, tick_size "
                "FROM symbols WHERE exchange = ?",
                (exchange.value,),
            ).fetchall()
        }
        now = datetime.now(IST).isoformat()
        seen: set[str] = set()
        added = updated = unchanged = skipped = 0
        for rec in records:
            sym = normalize_symbol(rec.symbol or "")
            if not sym or sym in seen:
                skipped += 1
                continue
            seen.add(sym)
            name = _clean_text(rec.name)
            isin = _clean_text(rec.isin)
            lot = _valid_lot(rec.lot_size)
            tick = _valid_tick(rec.tick_size)
            row = existing.get(sym)
            if row is None:
                if lot is None:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO symbols (symbol, exchange, name, isin, "
                    "lot_size, delisted_at, added_at, tick_size, "
                    "daily_band_pct) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL)",
                    (sym, exchange.value, name, isin, lot, now, tick),
                )
                added += 1
                continue
            merged = (
                name if name is not None else row["name"],
                isin if isin is not None else row["isin"],
                lot if lot is not None else row["lot_size"],
                tick if tick is not None else row["tick_size"],
            )
            if (
                merged[0] == row["name"]
                and merged[1] == row["isin"]
                and merged[2] == row["lot_size"]
                and _same_tick(merged[3], row["tick_size"])
            ):
                unchanged += 1
                continue
            conn.execute(
                "UPDATE symbols SET name = ?, isin = ?, lot_size = ?, "
                "tick_size = ? WHERE symbol = ? AND exchange = ?",
                (*merged, sym, exchange.value),
            )
            updated += 1
        return SymbolSyncResult(
            exchange=exchange, added=added, updated=updated,
            unchanged=unchanged, skipped=skipped,
        )

    # ── Validation hook used by the broker ─────────────────────────────

    def validate(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        exchange: Exchange,
    ) -> None:
        """Raise ``SymbolDelisted`` (always) or ``SymbolNotFound`` (strict)
        when a symbol can't be traded; return silently otherwise.
        """
        entry = self.get(conn, symbol, exchange)
        if entry is None:
            if self.strict:
                raise SymbolNotFound(
                    f"Symbol {symbol!r} on {exchange.value} not in master "
                    f"(strict mode). Add via SymbolMaster.upsert."
                )
            return
        if entry.delisted_at is not None:
            raise SymbolDelisted(
                f"Symbol {symbol!r} on {exchange.value} was delisted at "
                f"{entry.delisted_at.isoformat()}"
            )


def normalize_symbol(symbol: str) -> str:
    """Canonical identity for a symbol: surrounding whitespace stripped,
    upper-cased. Every read and write in the master goes through this so
    ``xyz`` and `` XYZ `` are the same row as ``XYZ`` — the same identity
    price providers resolve to — and a case variant can never pass as an
    unknown (lenient-mode tradeable) symbol when ``XYZ`` is delisted.
    """
    return symbol.strip().upper()


def _clean_text(s: str | None) -> str | None:
    """A stripped, non-empty string, else ``None`` (= not supplied)."""
    if not isinstance(s, str):
        return None
    return s.strip() or None


def _valid_lot(lot: object) -> int | None:
    """A whole lot size of at least one, else ``None`` (= not supplied)."""
    if isinstance(lot, bool):
        return None
    if isinstance(lot, int):
        return lot if lot >= 1 else None
    if isinstance(lot, float) and lot.is_integer() and lot >= 1:
        return int(lot)
    return None


def _valid_tick(tick: object) -> float | None:
    """A positive finite tick in rupees, else ``None`` (= not supplied)."""
    if isinstance(tick, bool) or not isinstance(tick, (int, float)):
        return None
    tick = float(tick)
    if not math.isfinite(tick) or tick <= 0:
        return None
    return tick


def _same_tick(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= 1e-9


def _parse_optional_float(s: str | None) -> float | None:
    """Parse an optional float column from a CSV row; treat blanks as None."""
    if s is None:
        return None
    s = s.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None
