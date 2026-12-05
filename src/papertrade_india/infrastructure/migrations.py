"""Schema migrations.

Why this module exists
----------------------
Pre-1.0, the package's first persistence layer ran ``executescript(SCHEMA)``
with ``CREATE TABLE IF NOT EXISTS`` on every connect. That's fine for
brand-new DBs but breaks the moment the schema *changes*: a 0.1.0 user
who upgrades to 0.2.0 won't get the new columns or indexes, because
``IF NOT EXISTS`` is a no-op when the table already exists. Versioned
migrations fix this.

Design
------
- Each migration is a function decorated with ``@migration(N)``. ``N`` is
  a positive integer; migrations apply in numeric order.
- A single ``schema_version`` table tracks the highest applied version.
  Brand-new DBs see no table; we create it and start from version 0.
- ``run_migrations(conn)`` applies all migrations strictly greater than
  the recorded version, in a transaction per migration.
- A migration that raises rolls back its own transaction; the package
  refuses to continue at a half-applied version.
- Forward-only: there is no downgrade path. Reverting deployments rarely
  needs DB rollback in practice, and offering it is a footgun.

Detecting legacy DBs (pre-versioning)
-------------------------------------
A 0.1.x DB has all the v1 tables (``account``, ``positions``, ``orders``,
etc.) but no ``schema_version`` row. We detect this and stamp it as
version 1 without re-running migration 001 — its DDL is ``IF NOT EXISTS``
so re-running would be safe, but the stamp is faster and tells future
maintainers what shape the DB started from.

Adding a new migration
----------------------
1. Add a ``@migration(N+1)`` function below the latest one.
2. Use ``ALTER TABLE`` / ``CREATE INDEX`` / DML, not ``CREATE TABLE``.
3. Add a test in ``tests/integration/test_migrations.py`` that
   synthesizes a v(N) DB and verifies the upgrade.
4. Update ``CHANGELOG.md`` with the migration's purpose.

The runner can be invoked from the CLI: ``papertrade-india migrate``.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Callable
from typing import TypeVar

from . import events as _events
from .symbols import normalize_symbol

logger = logging.getLogger(__name__)

# Registry: version → migration function. Populated by the @migration decorator.
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {}


F = TypeVar("F", bound=Callable[[sqlite3.Connection], None])


def migration(version: int) -> Callable[[F], F]:
    """Register ``fn`` as the migration for ``version``.

    Versions are positive integers; gaps are not allowed (1, 2, 3, …).
    Re-registering an existing version raises ``ValueError`` immediately
    — duplicate migration numbers in two PRs would silently overwrite,
    which is exactly the kind of bug versioning exists to catch.
    """

    def decorator(fn: F) -> F:
        if version <= 0:
            raise ValueError(f"migration version must be positive, got {version}")
        if version in MIGRATIONS:
            raise ValueError(
                f"migration {version} is already registered "
                f"(by {MIGRATIONS[version].__qualname__})"
            )
        MIGRATIONS[version] = fn
        return fn

    return decorator


# ── Migration 001: initial schema ──────────────────────────────────────


@migration(1)
def _v1_initial_schema(conn: sqlite3.Connection) -> None:
    """The package's day-one schema: account, positions, orders, trades,
    cash_movements, events, idempotency_keys, symbols, corporate_actions.

    Brand-new DBs run this in full. Legacy 0.1.x DBs already have these
    tables (the legacy detector stamps them at v1 without re-running),
    but the DDL is ``IF NOT EXISTS`` everywhere so re-running would be
    safe.

    We execute statements one at a time rather than ``executescript``
    because executescript silently issues COMMIT, which fights with
    our own transaction wrapping in ``run_migrations``.
    """
    for stmt in _split_statements(_INITIAL_SCHEMA_SQL):
        conn.execute(stmt)


# ── Migration 002: microstructure + settlement + new order columns ──


@migration(2)
def _v2_realism_extensions(conn: sqlite3.Connection) -> None:
    """Add the columns and tables needed for tick/lot/band rules,
    T+1 settlement, and the new order types (STOP, BRACKET, INTRADAY).

    Strategy
    --------
    Every change is additive at the data level — no rows lose meaning:

    - ``symbols.tick_size`` / ``daily_band_pct``: NULL means "use
      MicrostructureConfig defaults". Existing rows stay valid.
    - ``orders``: rebuilt to widen the ``order_type`` CHECK and add
      ``stop_price`` / ``target_price`` / ``parent_order_id`` /
      ``triggered_at`` / ``product_type``. Rebuild is necessary because
      SQLite can't ``ALTER TABLE ... DROP/REPLACE CONSTRAINT``. We use
      the canonical 12-step rebuild: create new, copy, drop, rename.
    - ``pending_settlements``: brand-new table, empty initially.

    Rebuild safety
    --------------
    ``run_migrations`` runs every migration with ``PRAGMA foreign_keys``
    OFF. That matters here: with FKs on, ``DROP TABLE orders`` is an
    implicit DELETE that cascades into ``trades`` and
    ``idempotency_keys`` (``ON DELETE CASCADE``), and the
    ``defer_foreign_keys`` below defers only the checks, not the
    cascade. The runner verifies ``foreign_key_check`` before COMMIT and
    restores the caller's FK setting afterwards. The whole thing runs
    inside the migration transaction so a crash mid-rebuild rolls back
    cleanly.
    """
    # --- symbols: tick + band (additive) -------------------------------------
    conn.execute("ALTER TABLE symbols ADD COLUMN tick_size REAL")
    conn.execute("ALTER TABLE symbols ADD COLUMN daily_band_pct REAL")

    # --- orders: rebuild with widened CHECK + new columns -------------------
    conn.execute("PRAGMA defer_foreign_keys=ON")

    conn.execute(
        """
        CREATE TABLE orders_new (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL,
            side TEXT NOT NULL CHECK(side IN ('buy','sell')),
            qty REAL NOT NULL CHECK(qty > 0),
            order_type TEXT NOT NULL CHECK(order_type IN (
                'market','limit','stop_market','stop_limit','bracket'
            )),
            status TEXT NOT NULL CHECK(status IN (
                'pending','filled','partially_filled',
                'cancelled','rejected','expired'
            )),
            filled_qty REAL NOT NULL DEFAULT 0,
            filled_avg_price REAL,
            limit_price REAL,
            fees_paid REAL NOT NULL DEFAULT 0,
            realized_pl REAL NOT NULL DEFAULT 0,
            time_in_force TEXT NOT NULL DEFAULT 'DAY',
            created_at TEXT NOT NULL,
            filled_at TEXT,
            cancelled_at TEXT,
            expired_at TEXT,
            rejection_reason TEXT,
            stop_price REAL,
            target_price REAL,
            parent_order_id TEXT,
            triggered_at TEXT,
            product_type TEXT NOT NULL DEFAULT 'delivery'
                CHECK(product_type IN ('delivery','intraday')),
            FOREIGN KEY (account_id) REFERENCES account(account_id)
                ON DELETE CASCADE
        )
        """,
    )
    conn.execute(
        """
        INSERT INTO orders_new (
            id, account_id, symbol, exchange, side, qty, order_type, status,
            filled_qty, filled_avg_price, limit_price, fees_paid, realized_pl,
            time_in_force, created_at, filled_at, cancelled_at, expired_at,
            rejection_reason
        )
        SELECT
            id, account_id, symbol, exchange, side, qty, order_type, status,
            filled_qty, filled_avg_price, limit_price, fees_paid, realized_pl,
            time_in_force, created_at, filled_at, cancelled_at, expired_at,
            rejection_reason
        FROM orders
        """,
    )
    conn.execute("DROP TABLE orders")
    conn.execute("ALTER TABLE orders_new RENAME TO orders")

    # Recreate the v1 indexes (rebuild dropped them with the table).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_account_status "
        "ON orders(account_id, status)",
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_account_created "
        "ON orders(account_id, created_at DESC)",
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_parent "
        "ON orders(parent_order_id)",
    )

    # --- pending settlements (new table) -------------------------------------
    for stmt in _split_statements(_SETTLEMENT_SCHEMA_SQL):
        conn.execute(stmt)

    # FK enforcement restored automatically at COMMIT.


# ── Migration 003: bonus / rights as first-class corporate-action types ──


@migration(3)
def _v3_bonus_and_rights(conn: sqlite3.Connection) -> None:
    """Widen ``corporate_actions.action_type`` to include 'bonus' and
    'rights' (and 'merger', 'spinoff' for forward compat).

    Why a rebuild rather than ALTER + new check
    -------------------------------------------
    SQLite can't drop or relax a CHECK constraint on an existing column
    via ALTER. We rebuild the table with the wider domain and copy the
    data, same as v2 did for ``orders``.

    Existing rows with ``action_type='split'`` or ``'dividend'`` keep
    their meaning. Bonus issues that were previously routed through
    ``apply_split`` are *not* retroactively reclassified — that would
    rewrite history. Going forward, callers should use
    :meth:`IndiaPaperBroker.apply_bonus` and
    :meth:`IndiaPaperBroker.apply_rights` to record the proper type.
    """
    conn.execute("PRAGMA defer_foreign_keys=ON")
    conn.execute(
        """
        CREATE TABLE corporate_actions_new (
            id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL,
            action_type TEXT NOT NULL CHECK(action_type IN (
                'split', 'dividend', 'bonus', 'rights', 'merger', 'spinoff'
            )),
            ratio_num INTEGER,
            ratio_den INTEGER,
            amount_per_share REAL,
            ex_date TEXT NOT NULL,
            notes TEXT,
            applied_at TEXT NOT NULL
        )
        """,
    )
    conn.execute(
        """
        INSERT INTO corporate_actions_new
        SELECT id, symbol, exchange, action_type, ratio_num, ratio_den,
               amount_per_share, ex_date, notes, applied_at
        FROM corporate_actions
        """,
    )
    conn.execute("DROP TABLE corporate_actions")
    conn.execute("ALTER TABLE corporate_actions_new RENAME TO corporate_actions")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_corporate_actions_symbol_date "
        "ON corporate_actions(symbol, ex_date)",
    )


# ── Migration 004: UI watchlist ────────────────────────────────────────


@migration(4)
def _v4_watchlist(conn: sqlite3.Connection) -> None:
    """A simple, ordered favorites list for the UI.

    Global (not per-account) — it's a display convenience, not trading
    state, matching the tool's single-user design. ``position`` keeps the
    user's ordering; ``symbol`` is the primary key so re-adding is a
    no-op/upsert.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS watchlist (
            symbol TEXT PRIMARY KEY,
            position INTEGER NOT NULL DEFAULT 0,
            added_at TEXT NOT NULL
        )
        """,
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_watchlist_position "
        "ON watchlist(position)",
    )


# ── Migration 005: stored symbols in normalized form ───────────────────


# Tables whose ``symbol`` column carries no uniqueness: a plain UPDATE
# can never collide. ``events.payload`` is JSON history and is left as
# written.
_V5_PLAIN_SYMBOL_TABLES = (
    "orders", "trades", "cash_movements", "corporate_actions",
    "pending_settlements",
)


@migration(5)
def _v5_normalize_stored_symbols(conn: sqlite3.Connection) -> None:
    """Rewrite every stored symbol to its normalized form
    (:func:`normalize_symbol`: surrounding whitespace stripped,
    upper-cased).

    Builds before order submission normalized symbols could store
    ``xyz`` or `` XYZ `` verbatim. Every reader now looks up ``XYZ``, so
    such a position could not be sold and such a symbol-master row was
    never found. DML only: no table, column or index changes, and no
    column changes meaning.

    Per table
    ---------
    - ``orders``, ``trades``, ``cash_movements`` (NULL symbols stay
      NULL), ``corporate_actions``, ``pending_settlements``: plain
      UPDATE. Nothing unique involves their symbol column.
    - In the three tables below, a symbol with no colliding variant is
      also renamed with a plain UPDATE; only real collisions merge.
    - ``positions`` (unique on account + symbol): rows of one account
      that normalize to the same symbol merge into one. ``qty`` is the
      sum and ``avg_cost`` the quantity-weighted average, so
      ``qty * avg_cost`` (the total cash spent, fees included) is
      preserved; if the summed quantity is zero, the largest
      ``avg_cost`` is kept to satisfy ``avg_cost > 0``. ``entry_date``
      is the earliest; ``exchange`` comes from the row that already had
      the canonical spelling, else from the largest quantity. Positions
      carry no realized-P&L or per-product columns (realized P&L lives
      on orders, trades and the account; the product is on orders), so
      nothing else needs combining. Rows are never merged across
      accounts.
    - ``symbols`` (unique on symbol + exchange): one whole row is kept.
      A delisted row wins over a listed one, so a case variant can never
      re-list a symbol (earliest ``delisted_at`` if several are). Among
      listed rows, the most complete wins: most non-NULL of ``name``,
      ``isin``, ``tick_size``, ``daily_band_pct``, then a non-default
      ``lot_size``. Ties go to the row already spelled canonically, then
      the earliest ``added_at``.
    - ``watchlist`` (unique on symbol): one row with the lowest
      ``position`` (the user's earliest placement) and the earliest
      ``added_at``.

    Values that normalize to an empty string are left alone (there is
    no name to give them). On a database that is already normalized the
    migration reads each symbol column once and writes nothing.
    """
    def renames(table: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for (raw,) in conn.execute(
            f"SELECT DISTINCT symbol FROM {table} WHERE symbol IS NOT NULL"
        ).fetchall():
            norm = normalize_symbol(raw)
            if norm and norm != raw:
                out[raw] = norm
        return out

    for table in _V5_PLAIN_SYMBOL_TABLES:
        for raw, norm in renames(table).items():
            conn.execute(
                f"UPDATE {table} SET symbol = ? WHERE symbol = ?", (norm, raw),
            )

    _v5_merge_positions(conn, normalize_symbol, renames("positions"))
    _v5_merge_symbols(conn, normalize_symbol, renames("symbols"))
    _v5_merge_watchlist(conn, normalize_symbol, renames("watchlist"))


def _v5_groups(
    rows: list[tuple],
    key: Callable[[tuple], tuple],
) -> dict[tuple, list[tuple]]:
    groups: dict[tuple, list[tuple]] = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return groups


def _v5_merge_positions(
    conn: sqlite3.Connection,
    normalize: Callable[[str], str],
    renames: dict[str, str],
) -> None:
    if not renames:
        return
    # Whole table, grouped in Python: an ``IN (...)`` list over every
    # variant could exceed SQLite's bound-variable limit. Columns are
    # read by position because the CLI's connection has no row factory.
    rows = conn.execute(
        "SELECT account_id, symbol, exchange, qty, avg_cost, entry_date "
        "FROM positions",
    ).fetchall()
    for (account_id, norm), group in _v5_groups(
        rows, lambda r: (r[0], normalize(r[1])),
    ).items():
        if not norm or all(r[1] == norm for r in group):
            continue  # already canonical, or nothing to rename it to
        if len(group) == 1:
            conn.execute(
                "UPDATE positions SET symbol = ? "
                "WHERE account_id = ? AND symbol = ?",
                (norm, account_id, group[0][1]),
            )
            continue
        qty = sum(r[3] for r in group)
        if qty > 0:
            avg_cost = sum(r[3] * r[4] for r in group) / qty
        else:
            avg_cost = max(r[4] for r in group)
        entry_date = min(r[5] for r in group)
        canonical = [r for r in group if r[1] == norm]
        exchange = (canonical or sorted(group, key=lambda r: -r[3]))[0][2]
        conn.executemany(
            "DELETE FROM positions WHERE account_id = ? AND symbol = ?",
            [(account_id, r[1]) for r in group],
        )
        conn.execute(
            "INSERT INTO positions "
            "(account_id, symbol, exchange, qty, avg_cost, entry_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (account_id, norm, exchange, qty, avg_cost, entry_date),
        )


def _v5_merge_symbols(
    conn: sqlite3.Connection,
    normalize: Callable[[str], str],
    renames: dict[str, str],
) -> None:
    if not renames:
        return
    cols = (
        "symbol, exchange, name, isin, lot_size, delisted_at, added_at, "
        "tick_size, daily_band_pct"
    )
    rows = conn.execute(f"SELECT {cols} FROM symbols").fetchall()

    def rank(r: tuple, norm: str) -> tuple:
        # Lower sorts first. Index map: 0 symbol, 1 exchange, 2 name,
        # 3 isin, 4 lot_size, 5 delisted_at, 6 added_at, 7 tick_size,
        # 8 daily_band_pct.
        delisted = r[5] is not None
        filled = sum(v is not None for v in (r[2], r[3], r[7], r[8]))
        return (
            0 if delisted else 1,
            r[5] or "",  # earliest delisting among delisted rows
            -filled,
            0 if (r[4] or 1) != 1 else 1,
            0 if r[0] == norm else 1,
            r[6] or "",
        )

    for (norm, exchange), group in _v5_groups(
        rows, lambda r: (normalize(r[0]), r[1]),
    ).items():
        if not norm or all(r[0] == norm for r in group):
            continue
        if len(group) == 1:
            conn.execute(
                "UPDATE symbols SET symbol = ? WHERE symbol = ? AND exchange = ?",
                (norm, group[0][0], exchange),
            )
            continue
        keep = min(group, key=lambda r: rank(r, norm))
        conn.executemany(
            "DELETE FROM symbols WHERE symbol = ? AND exchange = ?",
            [(r[0], exchange) for r in group],
        )
        conn.execute(
            f"INSERT INTO symbols ({cols}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (norm, *keep[1:]),
        )


def _v5_merge_watchlist(
    conn: sqlite3.Connection,
    normalize: Callable[[str], str],
    renames: dict[str, str],
) -> None:
    if not renames:
        return
    rows = conn.execute(
        "SELECT symbol, position, added_at FROM watchlist",
    ).fetchall()
    for (norm,), group in _v5_groups(rows, lambda r: (normalize(r[0]),)).items():
        if not norm or all(r[0] == norm for r in group):
            continue
        if len(group) == 1:
            conn.execute(
                "UPDATE watchlist SET symbol = ? WHERE symbol = ?",
                (norm, group[0][0]),
            )
            continue
        position = min(r[1] for r in group)
        added_at = min(r[2] for r in group)
        conn.executemany(
            "DELETE FROM watchlist WHERE symbol = ?", [(r[0],) for r in group],
        )
        conn.execute(
            "INSERT INTO watchlist (symbol, position, added_at) VALUES (?, ?, ?)",
            (norm, position, added_at),
        )


# ── Migration 006: indexes for the intraday replay ─────────────────────


@migration(6)
def _v6_intraday_replay_indexes(conn: sqlite3.Connection) -> None:
    """Two indexes for the reads the intraday replay makes.

    - ``trades(account_id, symbol, executed_at)``: a one-symbol replay
      (every ``sellable_qty`` and square-off check) reads only that
      symbol's trades, already in replay order, instead of walking the
      account's whole trade history through ``(account_id,
      executed_at)``. The trailing ``executed_at`` matters: the package
      never runs ``ANALYZE``, and without statistics SQLite prefers the
      existing ``(account_id, executed_at)`` index (it gives the ORDER
      BY for free) over a plain ``(account_id, symbol)`` one, which then
      goes unused.
    - ``orders(account_id, product_type)``: the "does this account have
      any INTRADAY buy" check that lets an account without intraday
      trading skip the replay.

    Pure index migration: no table, column or row changes, and
    ``IF NOT EXISTS`` so a fresh install and an upgraded file end with
    the same schema.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trades_account_symbol "
        "ON trades(account_id, symbol, executed_at)",
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_account_product "
        "ON orders(account_id, product_type)",
    )


# ── Public API ─────────────────────────────────────────────────────────


def current_version() -> int:
    """The highest registered migration number. Brand-new DBs target this."""
    return max(MIGRATIONS) if MIGRATIONS else 0


def applied_version(conn: sqlite3.Connection) -> int:
    """The highest migration recorded in ``schema_version``.

    Returns 0 if the table doesn't exist (or is empty).
    """
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM schema_version"
        ).fetchone()
    except sqlite3.OperationalError:
        # Table doesn't exist — pre-versioning DB.
        return 0
    return int(row["v"]) if row else 0


def run_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending migrations to ``conn``.

    Returns the list of versions that were applied (empty if up-to-date).
    Raises ``RuntimeError`` if the DB reports a version higher than the
    package knows about — that means a newer client wrote to it and an
    older one is reading. Refusing to operate is safer than corrupting
    the data.
    """
    _ensure_version_table(conn)

    # Legacy detection: tables exist but no version row. Stamp at v1.
    # If the legacy DB happens to be missing tables that v1 introduced
    # (truly old fragments, or the ``_synthesize_legacy_v1`` test
    # fixture which only seeds the detector keys), run v1's idempotent
    # body to fill the gaps before stamping. v1's DDL is all
    # ``CREATE TABLE IF NOT EXISTS``, so re-running is safe.
    if applied_version(conn) == 0 and _looks_like_legacy_v1(conn):
        logger.info(
            "Detected legacy v0.1.x database (tables present, no schema_version "
            "row). Backfilling missing v1 tables and stamping as schema_version=1.",
        )
        for stmt in _split_statements(_INITIAL_SCHEMA_SQL):
            conn.execute(stmt)
        _stamp_version(conn, 1)

    applied = applied_version(conn)
    target = current_version()

    if applied > target:
        raise RuntimeError(
            f"Database is at schema version {applied} but this client only "
            f"knows up to version {target}. Refusing to operate — "
            f"upgrade the papertrade-india package."
        )

    pending = sorted(v for v in MIGRATIONS if v > applied)
    if not pending:
        return []

    # Table rebuilds (v2 ``orders``, v3 ``corporate_actions``) DROP the old
    # table, and with FKs on that DROP is an implicit DELETE which fires
    # ON DELETE CASCADE into child tables — ``defer_foreign_keys`` only
    # defers the *checks*, not the cascade actions. That wiped ``trades``
    # and ``idempotency_keys`` on populated v1 upgrades. So enforcement is
    # switched off for the run (it can only change outside a transaction)
    # and integrity is verified with ``foreign_key_check`` before each
    # COMMIT instead.
    fk_was_on = _foreign_keys_on(conn)
    if conn.in_transaction:
        # The legacy stamp above opens an implicit transaction on
        # connections in Python's default isolation mode (the CLI's), and
        # the PRAGMA below would silently no-op inside it.
        conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    if _foreign_keys_on(conn):
        raise RuntimeError(
            "Could not disable foreign-key enforcement for migrations "
            "(a transaction is open); refusing to rebuild tables."
        )
    try:
        for v in pending:
            logger.info("Applying migration %d → %s", v, MIGRATIONS[v].__qualname__)
            # Each migration runs in its own IMMEDIATE transaction so a
            # failure leaves the previous state intact.
            conn.execute("BEGIN IMMEDIATE")
            try:
                before = _fk_violation_counts(conn)
                MIGRATIONS[v](conn)
                _stamp_version(conn, v)
                _assert_no_new_fk_violations(conn, v, before)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys = ON")

    return pending


def warn_if_trade_history_missing(
    conn: sqlite3.Connection, account_id: str,
) -> int:
    """Log one WARNING if ``account_id`` has filled orders with no trade.

    Builds before the foreign-key fix in :func:`run_migrations` deleted
    ``trades`` (and ``idempotency_keys``) rows while keeping ``orders``
    when they upgraded a first-version database. This check makes the
    damage visible instead of silent, and the warning names the two
    remedies: ``papertrade-india rebuild-trades``
    (:func:`rebuild_trade_history`, one aggregate trade per order) or a
    backup taken before the upgrade (the only source of per-fill
    detail). Once the history has been rebuilt the check finds nothing
    and stays quiet; an order that could not be rebuilt (no fill price)
    is still counted.

    Read-only and never raises: any error is logged at DEBUG and the
    function returns 0. Cost is one query whose two sides are each
    bounded by the account's own rows through the
    ``(account_id, ...)`` indexes on ``orders`` and ``trades`` (the
    trade side is materialized once, not probed per order). Returns
    the number of affected orders.
    """
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM orders "
            "WHERE account_id = ? AND filled_qty > 0 "
            "AND id NOT IN (SELECT order_id FROM trades WHERE account_id = ?)",
            (account_id, account_id),
        ).fetchone()
        missing = int(row[0]) if row else 0
    except Exception as e:  # noqa: BLE001 — a diagnostic must not block opening
        logger.debug("Trade-history check skipped for %s: %s", account_id, e)
        return 0
    if missing:
        logger.warning(
            "Account %r has %d filled order(s) with no trade rows: trade "
            "history for those orders is missing (lost in an upgrade by an "
            "older version of this package). Run `papertrade-india "
            "rebuild-trades --account %s` to rebuild one aggregate trade "
            "per order from the order rows, or restore a backup taken "
            "before the upgrade for per-fill detail.",
            account_id, missing, account_id,
        )
    return missing


EmitFn = Callable[..., None]


def rebuild_trade_history(
    conn: sqlite3.Connection,
    account_id: str,
    recorded_at_iso: str,
    emit: EmitFn | None = None,
) -> int:
    """Rebuild the trade rows an old upgrade deleted, from the orders.

    For every order of ``account_id`` with ``filled_qty > 0`` and no
    trade row, insert ONE trade built from the order's aggregate
    values: ``filled_qty`` as quantity, ``filled_avg_price`` as price,
    ``fees_paid``, ``realized_pl``, side and symbol, executed at
    ``filled_at`` (``created_at`` when that is NULL). Rows are inserted
    oldest first, so their rowids follow their timestamps.

    What is recovered: one aggregate trade per order, enough for the
    trade history, the per-product inventory replay and the
    "missing history" warning to agree with the order rows. What is NOT
    recovered: per-fill detail (a partially filled order's slices, each
    at its own price and time) and the idempotency keys, which named
    requests, not fills; only a backup taken before the upgrade has
    those. The rebuilt rows get new rowids above every existing trade,
    so a split or bonus applied before the rebuild does not count them
    among the trades it rescaled; the orders such old upgrades damaged
    predate intraday trading, so they open no intraday lots either way.

    The ``trades`` table has no column to mark a row as reconstructed,
    so the record of what was rebuilt is the ``trade_history_rebuilt``
    event (payload: ``count``, ``order_ids`` and, when any, the
    ``skipped_order_ids``). An order with filled quantity but no average
    fill price cannot be rebuilt (``trades.price`` is NOT NULL): it is
    skipped, named in the event, and still reported by
    :func:`warn_if_trade_history_missing`.

    Run it inside the caller's write transaction (``BEGIN IMMEDIATE``):
    every row and the event commit together. Idempotent: a second run
    finds no order without a trade, inserts nothing and records no
    event. Never touches cash, positions, the ledger or the order rows.
    ``emit``, when given, is called as ``emit(conn, event_type=...,
    payload=...)`` to record the event (the broker passes its context's
    emitter so subscribers hear about it); otherwise the event is
    written with :func:`infrastructure.events.emit`. Returns the number
    of trades rebuilt.
    """
    rows = conn.execute(
        "SELECT id, symbol, side, filled_qty, filled_avg_price, fees_paid, "
        "realized_pl, COALESCE(filled_at, created_at) AS executed_at "
        "FROM orders WHERE account_id = ? AND filled_qty > 0 "
        "AND id NOT IN (SELECT order_id FROM trades WHERE account_id = ?) "
        "ORDER BY COALESCE(filled_at, created_at), id",
        (account_id, account_id),
    ).fetchall()
    rebuilt: list[str] = []
    skipped: list[str] = []
    for r in rows:
        (order_id, symbol, side, qty, price, fees, realized_pl,
         executed_at) = tuple(r)
        if price is None:
            skipped.append(order_id)
            continue
        conn.execute(
            "INSERT INTO trades "
            "(id, order_id, account_id, symbol, side, qty, price, fees, "
            "realized_pl, executed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex[:12], order_id, account_id, symbol, side,
             qty, price, fees or 0.0, realized_pl or 0.0, executed_at),
        )
        rebuilt.append(order_id)
    if rebuilt:
        payload: dict = {"count": len(rebuilt), "order_ids": rebuilt}
        if skipped:
            payload["skipped_order_ids"] = skipped
        if emit is not None:
            emit(conn, event_type="trade_history_rebuilt", payload=payload)
        else:
            _events.emit(conn, event_type="trade_history_rebuilt",
                         recorded_at_iso=recorded_at_iso,
                         account_id=account_id, payload=payload)
        logger.info("Rebuilt %d trade row(s) for account %r from its "
                    "orders", len(rebuilt), account_id)
    if skipped:
        logger.warning(
            "Account %r: %d filled order(s) have no average fill price and "
            "their trade could not be rebuilt: %s",
            account_id, len(skipped), ", ".join(skipped),
        )
    return len(rebuilt)


# ── Internals ──────────────────────────────────────────────────────────


def _ensure_version_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def _split_statements(sql: str) -> list[str]:
    """Split a multi-statement SQL string into individual statements.

    SQLite's ``executescript`` runs them but auto-commits, which we
    can't tolerate inside our own transaction wrapping. ``execute``
    only accepts one statement at a time, so we split on ``;`` and
    skip blanks/comments.

    We deliberately don't try to handle SQL strings that contain
    semicolons inside string literals — none of our DDL has that.
    """
    out: list[str] = []
    for raw in sql.split(";"):
        s = raw.strip()
        if not s:
            continue
        # Drop SQL line comments. We never embed them inside multi-line
        # statements, so this is safe.
        cleaned = "\n".join(
            line for line in s.splitlines()
            if not line.lstrip().startswith("--")
        ).strip()
        if cleaned:
            out.append(cleaned)
    return out


def _stamp_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO schema_version (version) VALUES (?)",
        (version,),
    )


def _foreign_keys_on(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])


def _fk_violation_counts(conn: sqlite3.Connection) -> dict[tuple[str, str], int]:
    """Count ``foreign_key_check`` rows per (child table, parent table).

    Counted rather than compared row-by-row because a rebuilt child
    table may renumber its rowids.
    """
    counts: dict[tuple[str, str], int] = {}
    for row in conn.execute("PRAGMA foreign_key_check").fetchall():
        key = (row[0], row[2])
        counts[key] = counts.get(key, 0) + 1
    return counts


def _assert_no_new_fk_violations(
    conn: sqlite3.Connection,
    version: int,
    before: dict[tuple[str, str], int],
) -> None:
    """Raise if migration ``version`` introduced FK violations.

    Violations already present before the migration (an old orphan row)
    are tolerated so a damaged file can still be opened; they are
    neither repaired nor deleted here.
    """
    after = _fk_violation_counts(conn)
    new = {k: n for k, n in after.items() if n > before.get(k, 0)}
    if new:
        raise RuntimeError(
            f"Migration {version} would introduce foreign-key violations "
            f"{new}; rolled back."
        )


def _looks_like_legacy_v1(conn: sqlite3.Connection) -> bool:
    """Return True if the DB has v1's tables but no recorded version.

    Heuristic: the presence of ``account`` and ``positions`` is enough.
    A pristine new DB has neither; a v1 DB has both. This avoids
    false-positive stamps on totally empty files.
    """
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name IN ('account', 'positions')"
    ).fetchall()
    return len(rows) == 2


# ── v1 schema body ─────────────────────────────────────────────────────
#
# Kept in one big string so future-archaeologists can read the day-one
# schema in one place. Subsequent migrations should NOT modify this
# string — they should be ALTER statements in their own functions.

_INITIAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS account (
    account_id TEXT PRIMARY KEY,
    cash REAL NOT NULL CHECK(cash >= 0),
    realized_pl_total REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    qty REAL NOT NULL CHECK(qty >= 0),
    avg_cost REAL NOT NULL CHECK(avg_cost > 0),
    entry_date TEXT NOT NULL,
    PRIMARY KEY (account_id, symbol),
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    qty REAL NOT NULL CHECK(qty > 0),
    order_type TEXT NOT NULL CHECK(order_type IN ('market','limit')),
    status TEXT NOT NULL CHECK(status IN (
        'pending','filled','partially_filled',
        'cancelled','rejected','expired'
    )),
    filled_qty REAL NOT NULL DEFAULT 0,
    filled_avg_price REAL,
    limit_price REAL,
    fees_paid REAL NOT NULL DEFAULT 0,
    realized_pl REAL NOT NULL DEFAULT 0,
    time_in_force TEXT NOT NULL DEFAULT 'DAY',
    created_at TEXT NOT NULL,
    filled_at TEXT,
    cancelled_at TEXT,
    expired_at TEXT,
    rejection_reason TEXT,
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_orders_account_status
    ON orders(account_id, status);
CREATE INDEX IF NOT EXISTS idx_orders_account_created
    ON orders(account_id, created_at DESC);

CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fees REAL NOT NULL DEFAULT 0,
    realized_pl REAL NOT NULL DEFAULT 0,
    executed_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_trades_account_executed
    ON trades(account_id, executed_at DESC);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    account_id TEXT NOT NULL,
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    order_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_id, key),
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE,
    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created
    ON idempotency_keys(created_at);

CREATE TABLE IF NOT EXISTS symbols (
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL CHECK(exchange IN ('NSE','BSE')),
    name TEXT,
    isin TEXT,
    lot_size INTEGER NOT NULL DEFAULT 1 CHECK(lot_size >= 1),
    delisted_at TEXT,
    added_at TEXT NOT NULL,
    PRIMARY KEY (symbol, exchange)
);

CREATE INDEX IF NOT EXISTS idx_symbols_delisted
    ON symbols(delisted_at);

CREATE TABLE IF NOT EXISTS cash_movements (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN (
        'buy_principal', 'buy_fees',
        'sell_principal', 'sell_fees',
        'dividend', 'adjustment', 'initial_capital'
    )),
    order_id TEXT,
    symbol TEXT,
    notes TEXT,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cash_movements_account_recorded
    ON cash_movements(account_id, recorded_at DESC);

CREATE INDEX IF NOT EXISTS idx_cash_movements_order
    ON cash_movements(order_id);

CREATE TABLE IF NOT EXISTS corporate_actions (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK(action_type IN ('split', 'dividend')),
    ratio_num INTEGER,
    ratio_den INTEGER,
    amount_per_share REAL,
    ex_date TEXT NOT NULL,
    notes TEXT,
    applied_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_corporate_actions_symbol_date
    ON corporate_actions(symbol, ex_date);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    account_id TEXT,
    event_type TEXT NOT NULL,
    order_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_account_recorded
    ON events(account_id, recorded_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_type_recorded
    ON events(event_type, recorded_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_order
    ON events(order_id);
"""


# ── v2 schema additions ──────────────────────────────────────────────


_SETTLEMENT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pending_settlements (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy','sell')),
    qty REAL NOT NULL,
    cash_delta REAL NOT NULL DEFAULT 0,
    trade_date TEXT NOT NULL,
    settle_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','settled','cancelled')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pending_settlements_due
    ON pending_settlements(account_id, status, settle_on);
"""
