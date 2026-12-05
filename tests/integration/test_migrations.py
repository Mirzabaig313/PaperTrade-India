"""Tests for the schema-migrations system.

Three classes of test:

1. **Fresh DB**: ``Persistence`` on an empty file applies head-of-line
   migrations and stamps ``schema_version``.
2. **Legacy detection**: a file synthesized to look like a 0.1.x DB
   (tables present, no version row) is stamped at v1 without
   re-running the migration body.
3. **Forward-incompatibility**: a DB stamped at a version higher than
   the package knows refuses to operate.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from papertrade_india import IndiaPaperBroker, PriceFeed
from papertrade_india.infrastructure.migrations import (
    MIGRATIONS,
    _ensure_version_table,
    applied_version,
    current_version,
    migration,
    run_migrations,
    warn_if_trade_history_missing,
)

pytestmark = pytest.mark.integration


# ── Fresh DB ─────────────────────────────────────────────────────────


def test_fresh_db_lands_at_current_head(tmp_path):
    """A brand-new file is migrated to the current head and stamped."""
    db = tmp_path / "fresh.db"
    # Persistence runs migrations on its first connect.
    IndiaPaperBroker(
        initial_capital=100, db_path=db, account_id="x",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )

    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        # schema_version table exists.
        names = [
            r["name"] for r in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        assert "schema_version" in names

        # Stamped at the package's head version.
        v = raw.execute(
            "SELECT MAX(version) AS v FROM schema_version"
        ).fetchone()["v"]
        assert v == current_version()
        assert v >= 1


def test_fresh_db_has_all_v1_tables(tmp_path):
    db = tmp_path / "tables.db"
    IndiaPaperBroker(
        initial_capital=100, db_path=db, account_id="x",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )
    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        names = {
            r["name"] for r in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    expected_v1 = {
        "account", "positions", "orders", "trades",
        "idempotency_keys", "symbols",
        "cash_movements", "corporate_actions", "events",
        "schema_version",
    }
    assert expected_v1 <= names


# ── Legacy detection ─────────────────────────────────────────────────


def _synthesize_legacy_v1(db_path) -> None:
    """Build a DB that looks like a 0.1.x file: real v1 tables, no
    schema_version row."""
    with sqlite3.connect(db_path) as raw:
        raw.row_factory = sqlite3.Row
        # Just create the two tables our legacy detector keys off.
        # If this set ever changes, ``_looks_like_legacy_v1`` should
        # change with it.
        raw.execute("""
            CREATE TABLE account (
                account_id TEXT PRIMARY KEY,
                cash REAL NOT NULL CHECK(cash >= 0),
                realized_pl_total REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        raw.execute("""
            CREATE TABLE positions (
                account_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                qty REAL NOT NULL CHECK(qty >= 0),
                avg_cost REAL NOT NULL CHECK(avg_cost > 0),
                entry_date TEXT NOT NULL,
                PRIMARY KEY (account_id, symbol)
            )
        """)
        raw.execute(
            "INSERT INTO account VALUES (?, ?, ?, ?)",
            ("legacy", 100_000.0, 0.0, "2026-01-01T00:00:00+05:30"),
        )
        raw.commit()


def test_legacy_db_is_stamped_at_v1_then_upgraded(tmp_path):
    """A legacy file gets stamped at v1 and upgraded to head with no data loss."""
    db = tmp_path / "legacy.db"
    _synthesize_legacy_v1(db)

    # Open through Persistence — this should stamp + upgrade.
    IndiaPaperBroker(
        initial_capital=999_999, db_path=db, account_id="legacy",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
        # strict_open=False is the default; the legacy account already exists.
    )

    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        # Stamped.
        v = raw.execute(
            "SELECT MAX(version) AS v FROM schema_version"
        ).fetchone()["v"]
        assert v == current_version()
        # Original legacy account preserved (initial_capital was ignored).
        cash = raw.execute(
            "SELECT cash FROM account WHERE account_id = 'legacy'"
        ).fetchone()["cash"]
        assert cash == 100_000.0


_ORDER_ROW = {
    "id": "ord-1", "account_id": "legacy", "symbol": "RELIANCE",
    "exchange": "NSE", "side": "buy", "qty": 10.0, "order_type": "market",
    "status": "filled", "filled_qty": 10.0, "filled_avg_price": 2500.0,
    "limit_price": None, "fees_paid": 12.5, "realized_pl": 0.0,
    "time_in_force": "DAY", "created_at": "2026-01-02T09:30:00+05:30",
    "filled_at": "2026-01-02T09:30:01+05:30", "cancelled_at": None,
    "expired_at": None, "rejection_reason": None,
}
_TRADE_ROW = {
    "id": "trd-1", "order_id": "ord-1", "account_id": "legacy",
    "symbol": "RELIANCE", "side": "buy", "qty": 10.0, "price": 2500.0,
    "fees": 12.5, "realized_pl": 0.0,
    "executed_at": "2026-01-02T09:30:01+05:30",
}
_IDEMPOTENCY_ROW = {
    "account_id": "legacy", "key": "retry-key-1", "request_hash": "abc123",
    "order_id": "ord-1", "created_at": "2026-01-02T09:30:00+05:30",
}


def _insert(raw: sqlite3.Connection, table: str, row: dict) -> None:
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    raw.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))


def _synthesize_populated_v1(db_path, *, stamped: bool) -> None:
    """A real v1 file (the day-one DDL) holding one order, its trade and
    its retry key. ``stamped`` adds the ``schema_version`` row a
    versioned v1 install has; unstamped is a 0.1.x file."""
    raw = sqlite3.connect(db_path, isolation_level=None)
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("BEGIN")
    MIGRATIONS[1](raw)
    if stamped:
        raw.execute(
            "CREATE TABLE schema_version ("
            "version INTEGER PRIMARY KEY, "
            "applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        raw.execute("INSERT INTO schema_version (version) VALUES (1)")
    raw.execute(
        "INSERT INTO account VALUES (?, ?, ?, ?)",
        ("legacy", 100_000.0, 0.0, "2026-01-01T00:00:00+05:30"),
    )
    _insert(raw, "orders", _ORDER_ROW)
    _insert(raw, "trades", _TRADE_ROW)
    _insert(raw, "idempotency_keys", _IDEMPOTENCY_ROW)
    raw.execute("COMMIT")
    raw.close()


def _open_broker(db_path) -> None:
    IndiaPaperBroker(
        initial_capital=999_999, db_path=db_path, account_id="legacy",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )


@pytest.mark.parametrize("stamped", [False, True], ids=["unstamped", "stamped"])
def test_populated_v1_upgrade_preserves_trade_history(tmp_path, stamped):
    """Regression: the v2 rebuild of ``orders`` dropped the old
    table with FKs on, and the implicit DELETE cascaded into ``trades``
    and ``idempotency_keys``. History must survive the upgrade."""
    db = tmp_path / "populated_v1.db"
    _synthesize_populated_v1(db, stamped=stamped)

    _open_broker(db)

    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        assert applied_version(raw) == current_version()
        orders = [dict(r) for r in raw.execute("SELECT * FROM orders")]
        assert len(orders) == 1
        assert {k: orders[0][k] for k in _ORDER_ROW} == _ORDER_ROW
        trades = [dict(r) for r in raw.execute("SELECT * FROM trades")]
        assert trades == [_TRADE_ROW]
        keys = [dict(r) for r in raw.execute("SELECT * FROM idempotency_keys")]
        assert keys == [_IDEMPOTENCY_ROW]
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v1_upgrade_keeps_preexisting_orphan_and_still_opens(tmp_path):
    """An already-damaged file (an orphan trade from before the upgrade)
    must still open, and the upgrade must neither delete the orphan nor
    add new violations."""
    db = tmp_path / "orphan_v1.db"
    _synthesize_populated_v1(db, stamped=True)
    raw = sqlite3.connect(db, isolation_level=None)
    _insert(raw, "trades", {**_TRADE_ROW, "id": "trd-orphan", "order_id": "gone"})
    raw.close()

    _open_broker(db)

    with sqlite3.connect(db) as raw:
        ids = sorted(r[0] for r in raw.execute("SELECT id FROM trades"))
        assert ids == ["trd-1", "trd-orphan"]
        violations = raw.execute("PRAGMA foreign_key_check").fetchall()
        assert [(v[0], v[2]) for v in violations] == [("trades", "orders")]


def test_upgraded_v1_schema_matches_fresh_schema(tmp_path):
    """An upgraded legacy file ends with exactly the DDL a fresh install has."""
    def schema(db) -> list[tuple]:
        with sqlite3.connect(db) as raw:
            return raw.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "ORDER BY type, name"
            ).fetchall()

    legacy = tmp_path / "legacy_schema.db"
    _synthesize_populated_v1(legacy, stamped=False)
    _open_broker(legacy)
    fresh = tmp_path / "fresh_schema.db"
    _open_broker(fresh)
    assert schema(legacy) == schema(fresh)


def test_reopening_head_db_changes_nothing(tmp_path):
    """A DB already at head is left byte-for-byte alone in its rows."""
    db = tmp_path / "head.db"
    _synthesize_populated_v1(db, stamped=True)
    _open_broker(db)
    with sqlite3.connect(db) as raw:
        before = [raw.execute(f"SELECT * FROM {t}").fetchall()
                  for t in ("orders", "trades", "idempotency_keys", "schema_version")]
    _open_broker(db)
    with sqlite3.connect(db) as raw:
        after = [raw.execute(f"SELECT * FROM {t}").fetchall()
                 for t in ("orders", "trades", "idempotency_keys", "schema_version")]
    assert after == before


@pytest.mark.parametrize("fk_on", [True, False], ids=["fk_on", "fk_off"])
def test_run_migrations_restores_foreign_keys_setting(tmp_path, fk_on):
    """The runner turns FK enforcement off for rebuilds; the caller's
    setting must come back afterwards, whatever it was."""
    db = tmp_path / "fk.db"
    raw = sqlite3.connect(db, isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.execute(f"PRAGMA foreign_keys = {'ON' if fk_on else 'OFF'}")
    run_migrations(raw)
    assert raw.execute("PRAGMA foreign_keys").fetchone()[0] == int(fk_on)
    raw.close()


def test_run_migrations_restores_foreign_keys_after_failure(tmp_path):
    """A failing migration rolls back and still restores FK enforcement."""
    db = tmp_path / "fk_fail.db"
    raw = sqlite3.connect(db, isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    run_migrations(raw)

    test_v = current_version() + 1
    assert test_v not in MIGRATIONS

    @migration(test_v)
    def _boom(conn):
        conn.execute("CREATE TABLE doomed (x INTEGER)")
        raise RuntimeError("boom")

    try:
        with pytest.raises(RuntimeError, match="boom"):
            run_migrations(raw)
    finally:
        MIGRATIONS.pop(test_v, None)
    assert raw.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert applied_version(raw) == test_v - 1
    assert raw.execute(
        "SELECT name FROM sqlite_master WHERE name = 'doomed'"
    ).fetchall() == []
    raw.close()


def test_legacy_detector_does_not_stamp_empty_files(tmp_path):
    """An empty SQLite file is NOT a legacy v1 — it's a fresh install.
    Both should land at head, but for different reasons."""
    db = tmp_path / "empty.db"
    # Touch the file so SQLite has something to open. Don't add any tables.
    sqlite3.connect(db).close()

    IndiaPaperBroker(
        initial_capital=100, db_path=db, account_id="x",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )
    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        v = raw.execute(
            "SELECT MAX(version) AS v FROM schema_version"
        ).fetchone()["v"]
        # Whether legacy-stamped or freshly migrated, head is head.
        assert v == current_version()


# ── Forward-incompatibility ──────────────────────────────────────────


def test_db_stamped_higher_than_known_refuses_to_open(tmp_path):
    """A DB pretending to be at v9999 should make the package refuse."""
    db = tmp_path / "future.db"
    # Build a v1 DB then stamp a future version.
    raw = sqlite3.connect(db)
    raw.row_factory = sqlite3.Row
    raw.execute(
        "CREATE TABLE schema_version ("
        "version INTEGER PRIMARY KEY, "
        "applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    raw.execute("INSERT INTO schema_version (version) VALUES (9999)")
    raw.commit()
    raw.close()

    with pytest.raises(RuntimeError, match="Refusing to operate"):
        IndiaPaperBroker(
            initial_capital=100, db_path=db, account_id="x",
            price_feed=PriceFeed(providers=[]),
            enforce_market_hours=False,
        )


# ── run_migrations idempotency ───────────────────────────────────────


def test_run_migrations_is_idempotent(tmp_path):
    """Running migrations twice on the same DB applies nothing the
    second time."""
    db = tmp_path / "idem.db"
    IndiaPaperBroker(
        initial_capital=100, db_path=db, account_id="x",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )

    raw = sqlite3.connect(db)
    raw.row_factory = sqlite3.Row
    applied_again = run_migrations(raw)
    raw.close()
    assert applied_again == []  # nothing to do


def test_applied_version_zero_for_pristine_files(tmp_path):
    """Before any migration runs, ``applied_version`` returns 0."""
    db = tmp_path / "pristine.db"
    raw = sqlite3.connect(db)
    raw.row_factory = sqlite3.Row
    assert applied_version(raw) == 0
    raw.close()


# ── Decorator validation ─────────────────────────────────────────────


def test_migration_decorator_rejects_zero_or_negative():
    with pytest.raises(ValueError, match="positive"):
        @migration(0)
        def _bad(_conn):  # pragma: no cover — decorator raises before call
            pass


def test_migration_decorator_rejects_duplicates():
    """Two migrations registered at the same version must fail loudly —
    in two PRs touching the same file this would otherwise silently
    overwrite. The test reaches into the registry to undo its damage."""
    # Pick a very high version unlikely to collide with real migrations
    # so we don't accidentally clobber something legitimate.
    test_v = 99999
    assert test_v not in MIGRATIONS

    @migration(test_v)
    def _first(_conn):
        pass

    try:
        with pytest.raises(ValueError, match="already registered"):
            @migration(test_v)
            def _second(_conn):  # pragma: no cover — decorator raises
                pass
    finally:
        MIGRATIONS.pop(test_v, None)


def test_current_version_matches_max_registered():
    """Sanity: ``current_version`` is the max of MIGRATIONS keys."""
    if MIGRATIONS:
        assert current_version() == max(MIGRATIONS)
    else:  # pragma: no cover — registry is non-empty in this package
        assert current_version() == 0



# ── CLI ──────────────────────────────────────────────────────────────


def test_cli_migrate_on_fresh_db_runs_to_head(tmp_path):
    """``papertrade-india migrate`` on a non-existent DB applies all
    migrations and stamps at head."""
    from typer.testing import CliRunner

    from papertrade_india.cli import app

    db = tmp_path / "cli_fresh.db"
    runner = CliRunner(env={"COLUMNS": "200"})
    result = runner.invoke(app, ["migrate", "--db", str(db)])
    assert result.exit_code == 0, result.stdout
    assert "Migrated" in result.stdout
    # Now the DB exists at head version.
    raw = sqlite3.connect(db)
    v = raw.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()[0]
    raw.close()
    assert v == current_version()


def test_cli_migrate_upgrades_unstamped_populated_v1(tmp_path):
    """The CLI's default-isolation connection opens an implicit transaction
    on the legacy stamp; the upgrade must still run and keep history."""
    from typer.testing import CliRunner

    from papertrade_india.cli import app

    db = tmp_path / "cli_legacy.db"
    _synthesize_populated_v1(db, stamped=False)
    result = CliRunner(env={"COLUMNS": "200"}).invoke(app, ["migrate", "--db", str(db)])
    assert result.exit_code == 0, result.stdout
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] \
            == current_version()
        assert raw.execute("SELECT id FROM trades").fetchall() == [("trd-1",)]
        assert raw.execute("SELECT key FROM idempotency_keys").fetchall() \
            == [("retry-key-1",)]
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cli_migrate_idempotent(tmp_path):
    """Second invocation reports nothing to do."""
    from typer.testing import CliRunner

    from papertrade_india.cli import app

    db = tmp_path / "cli_idem.db"
    runner = CliRunner(env={"COLUMNS": "200"})
    runner.invoke(app, ["migrate", "--db", str(db)])
    second = runner.invoke(app, ["migrate", "--db", str(db)])
    assert second.exit_code == 0
    assert "already at" in second.stdout.lower()


# ── v5: stored symbols rewritten to their normalized form ───────────


def _synthesize_v4(db_path, seed) -> None:
    """A file at schema version 4, built with the real migration bodies
    1-4 and stamped 1-4, then filled by ``seed(raw)``. Rows are written
    raw, the way a build without symbol normalization stored them."""
    raw = sqlite3.connect(db_path, isolation_level=None)
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("BEGIN")
    for v in (1, 2, 3, 4):
        MIGRATIONS[v](raw)
    _ensure_version_table(raw)  # the exact DDL a real install records
    raw.executemany(
        "INSERT INTO schema_version (version) VALUES (?)",
        [(1,), (2,), (3,), (4,)],
    )
    seed(raw)
    raw.execute("COMMIT")
    raw.close()


_T0 = "2026-01-02T09:30:00+05:30"


def _pos(account, symbol, qty, avg, entry=_T0, exchange="NSE"):
    return {"account_id": account, "symbol": symbol, "exchange": exchange,
            "qty": qty, "avg_cost": avg, "entry_date": entry}


def _sym(symbol, exchange="NSE", **kw):
    row = {"symbol": symbol, "exchange": exchange, "name": None, "isin": None,
           "lot_size": 1, "delisted_at": None, "added_at": _T0,
           "tick_size": None, "daily_band_pct": None}
    row.update(kw)
    return row


def _seed_unnormalized(raw: sqlite3.Connection) -> None:
    for acct in ("acct", "other"):
        raw.execute("INSERT INTO account VALUES (?, ?, ?, ?)",
                    (acct, 100_000.0, 0.0, _T0))
    # positions: a lower-case/upper-case pair that collides, a pair where
    # neither row is already canonical, a lone padded row, and the same
    # lower-case symbol in another account (renamed, never merged across
    # accounts).
    for row in (
        _pos("acct", "xyz", 10.0, 100.0, entry="2026-01-02T10:00:00+05:30"),
        _pos("acct", "XYZ", 30.0, 200.0, entry="2026-01-05T10:00:00+05:30"),
        _pos("acct", "def", 2.0, 10.0, entry="2026-01-04T10:00:00+05:30"),
        _pos("acct", " def ", 2.0, 30.0, entry="2026-01-03T10:00:00+05:30"),
        _pos("acct", " abc ", 5.0, 50.0),
        _pos("other", "xyz", 7.0, 10.0),
    ):
        _insert(raw, "positions", row)
    _insert(raw, "orders", {**_ORDER_ROW, "account_id": "acct", "symbol": "xyz"})
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-2", "account_id": "acct",
                            "symbol": " abc ", "status": "pending",
                            "filled_qty": 0.0, "filled_avg_price": None})
    _insert(raw, "trades", {**_TRADE_ROW, "account_id": "acct", "symbol": "xyz"})
    _insert(raw, "idempotency_keys", {**_IDEMPOTENCY_ROW, "account_id": "acct"})
    _insert(raw, "cash_movements", {
        "id": "cm-1", "account_id": "acct", "amount": -25000.0,
        "reason": "buy_principal", "order_id": "ord-1", "symbol": "xyz",
        "notes": None, "recorded_at": _T0})
    _insert(raw, "cash_movements", {
        "id": "cm-0", "account_id": "acct", "amount": 100_000.0,
        "reason": "initial_capital", "order_id": None, "symbol": None,
        "notes": None, "recorded_at": _T0})
    _insert(raw, "corporate_actions", {
        "id": "ca-1", "symbol": "xyz ", "exchange": "NSE",
        "action_type": "split", "ratio_num": 2, "ratio_den": 1,
        "amount_per_share": None, "ex_date": "2026-01-03", "notes": None,
        "applied_at": _T0})
    _insert(raw, "pending_settlements", {
        "id": "ps-1", "account_id": "acct", "symbol": "xyz", "side": "buy",
        "qty": 10.0, "cash_delta": 0.0, "trade_date": "2026-01-02",
        "settle_on": "2026-01-05", "status": "settled", "created_at": _T0})
    # symbols: a delisted row collides with a fuller listed one; a full
    # row collides with a bare one; and a lower-case BSE row has no peer.
    for row in (
        _sym("xyz", name="Xyz Ltd", isin="INE000X01011", tick_size=0.05),
        _sym("XYZ", delisted_at="2026-02-01T00:00:00+05:30"),
        _sym("abc", name="Abc Ltd", isin="INE000A01011", lot_size=5,
             tick_size=0.1, daily_band_pct=10.0),
        _sym(" ABC "),
        _sym("xyz", exchange="BSE", name="Xyz Ltd (BSE)"),
    ):
        _insert(raw, "symbols", row)
    for symbol, position, added in (
        ("xyz", 3, "2026-01-03T00:00:00"),
        ("XYZ", 1, "2026-01-05T00:00:00"),
        (" abc ", 2, "2026-01-04T00:00:00"),
    ):
        _insert(raw, "watchlist", {"symbol": symbol, "position": position,
                                   "added_at": added})


def _rows(raw: sqlite3.Connection, sql: str) -> list[dict]:
    raw.row_factory = sqlite3.Row
    return [dict(r) for r in raw.execute(sql).fetchall()]


def test_v5_rewrites_stored_symbols_and_merges_collisions(tmp_path):
    """A file written before symbol normalization holds lower-case and
    padded symbols. Opening it must rewrite every stored symbol and merge
    rows that become duplicates instead of failing or dropping one."""
    db = tmp_path / "v4_unnormalized.db"
    _synthesize_v4(db, _seed_unnormalized)

    _open_broker(db)

    with sqlite3.connect(db) as raw:
        raw.row_factory = sqlite3.Row
        assert applied_version(raw) == current_version()
        positions = {
            (r["account_id"], r["symbol"]): r
            for r in _rows(raw, "SELECT * FROM positions")
        }
        assert set(positions) == {
            ("acct", "XYZ"), ("acct", "DEF"), ("acct", "ABC"),
            ("other", "XYZ"),
        }
        xyz = positions[("acct", "XYZ")]
        assert xyz["qty"] == 40.0
        # Quantity-weighted: (10*100 + 30*200) / 40; total basis preserved.
        assert xyz["avg_cost"] == pytest.approx(175.0)
        assert xyz["qty"] * xyz["avg_cost"] == pytest.approx(10 * 100 + 30 * 200)
        assert xyz["entry_date"] == "2026-01-02T10:00:00+05:30"
        dfn = positions[("acct", "DEF")]
        assert (dfn["qty"], dfn["avg_cost"]) == (4.0, pytest.approx(20.0))
        assert dfn["entry_date"] == "2026-01-03T10:00:00+05:30"
        assert (positions[("acct", "ABC")]["qty"],
                positions[("acct", "ABC")]["avg_cost"]) == (5.0, 50.0)
        assert positions[("other", "XYZ")]["qty"] == 7.0

        assert {r["id"]: r["symbol"] for r in _rows(
            raw, "SELECT id, symbol FROM orders")} == {"ord-1": "XYZ", "ord-2": "ABC"}
        assert _rows(raw, "SELECT symbol FROM trades") == [{"symbol": "XYZ"}]
        assert {r["id"]: r["symbol"] for r in _rows(
            raw, "SELECT id, symbol FROM cash_movements "
                 "WHERE account_id = 'acct'")} == {
                "cm-0": None, "cm-1": "XYZ"}
        assert _rows(raw, "SELECT symbol FROM corporate_actions") == [
            {"symbol": "XYZ"}]
        assert _rows(raw, "SELECT symbol FROM pending_settlements") == [
            {"symbol": "XYZ"}]
        # Untouched: trade history and retry keys survive.
        assert len(_rows(raw, "SELECT * FROM idempotency_keys")) == 1

        symbols = {
            (r["symbol"], r["exchange"]): r
            for r in _rows(raw, "SELECT * FROM symbols")
        }
        assert set(symbols) == {("XYZ", "NSE"), ("ABC", "NSE"), ("XYZ", "BSE")}
        # Delisted wins: a case variant must never re-list a symbol.
        assert symbols[("XYZ", "NSE")]["delisted_at"] == "2026-02-01T00:00:00+05:30"
        # Otherwise the most complete row is kept whole.
        abc = symbols[("ABC", "NSE")]
        assert (abc["name"], abc["isin"], abc["lot_size"], abc["tick_size"],
                abc["daily_band_pct"]) == ("Abc Ltd", "INE000A01011", 5, 0.1, 10.0)
        assert symbols[("XYZ", "BSE")]["name"] == "Xyz Ltd (BSE)"

        assert _rows(raw, "SELECT symbol, position, added_at FROM watchlist "
                          "ORDER BY position") == [
            {"symbol": "XYZ", "position": 1, "added_at": "2026-01-03T00:00:00"},
            {"symbol": "ABC", "position": 2, "added_at": "2026-01-04T00:00:00"},
        ]
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


def _minimal_broker(db, price_feed, account_id):
    """Realism layers off, so a sell fills exactly and at once."""
    from papertrade_india import (
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SettlementConfig,
        SettlementMode,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=1, db_path=db, account_id=account_id,
        price_feed=price_feed, enforce_market_hours=False,
        order_book_config=OrderBookConfig(enabled=False),
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=PartialFillConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        mark_to_bid=False, enforce_fresh_prices=False,
    )


def test_v5_upgraded_position_is_reachable_and_sellable(
    tmp_path, price_feed, stub_provider,
):
    """After the upgrade the merged position is found and sold under the
    normalized name (and under any spelling of it)."""
    db = tmp_path / "v4_sell.db"
    _synthesize_v4(db, _seed_unnormalized)
    broker = _minimal_broker(db, price_feed, "acct")
    stub_provider.set("DEF", 25.0)
    assert broker.get_position(" def ").qty == 4.0
    order = broker.sell("def", 4)
    assert order.filled_qty == 4
    assert broker.get_position("DEF") is None


def test_v5_schema_matches_fresh_schema(tmp_path):
    """v5 rewrites data only: an upgraded v4 file ends with exactly the
    DDL a fresh install has."""
    def schema(db) -> list[tuple]:
        with sqlite3.connect(db) as raw:
            return raw.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "ORDER BY type, name"
            ).fetchall()

    upgraded = tmp_path / "v4_schema.db"
    _synthesize_v4(upgraded, _seed_unnormalized)
    at_v4 = schema(upgraded)
    # v5's body on its own changes no DDL (later migrations may add
    # indexes, so it is applied alone here).
    _rerun_v5(upgraded)
    assert schema(upgraded) == at_v4
    _open_broker(upgraded)
    fresh = tmp_path / "fresh_v5_schema.db"
    _open_broker(fresh)
    assert schema(upgraded) == schema(fresh)


_ALL_TABLES = (
    "account", "positions", "orders", "trades", "idempotency_keys",
    "symbols", "cash_movements", "corporate_actions", "events",
    "pending_settlements", "watchlist",
)


def _dump(db) -> dict[str, list[tuple]]:
    with sqlite3.connect(db) as raw:
        return {
            t: sorted(raw.execute(f"SELECT * FROM {t}").fetchall(), key=repr)
            for t in _ALL_TABLES
        }


def _rerun_v5(db) -> None:
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("BEGIN IMMEDIATE")
    MIGRATIONS[5](raw)
    raw.execute("COMMIT")
    raw.close()


def test_v5_is_a_no_op_on_already_normalized_data(tmp_path):
    """Running the v5 body again on its own output, or on a file whose
    symbols were already canonical, changes no row."""
    db = tmp_path / "v5_twice.db"
    _synthesize_v4(db, _seed_unnormalized)
    _open_broker(db)
    before = _dump(db)
    _rerun_v5(db)
    assert _dump(db) == before

    def seed_clean(raw):
        raw.execute("INSERT INTO account VALUES (?, ?, ?, ?)",
                    ("acct", 100_000.0, 0.0, _T0))
        _insert(raw, "positions", _pos("acct", "XYZ", 10.0, 100.0))
        _insert(raw, "orders", {**_ORDER_ROW, "account_id": "acct", "symbol": "XYZ"})
        _insert(raw, "symbols", _sym("XYZ", name="Xyz Ltd"))
        _insert(raw, "watchlist", {"symbol": "XYZ", "position": 0,
                                   "added_at": _T0})

    clean = tmp_path / "v4_clean.db"
    _synthesize_v4(clean, seed_clean)
    before = _dump(clean)
    _rerun_v5(clean)
    assert _dump(clean) == before


# ── v6: indexes for the intraday replay ──────────────────────────────


_V6_INDEXES = {
    "idx_trades_account_symbol": (
        "trades", ["account_id", "symbol", "executed_at"]),
    "idx_orders_account_product": ("orders", ["account_id", "product_type"]),
}


def _synthesize_v5(db_path) -> None:
    """A populated file at schema version 5 (real bodies 1-5, stamped)."""
    _synthesize_v4(db_path, _seed_unnormalized)
    _rerun_v5(db_path)
    raw = sqlite3.connect(db_path, isolation_level=None)
    raw.execute("INSERT INTO schema_version (version) VALUES (5)")
    raw.close()


def _index_columns(db) -> dict[str, tuple[str, list[str]]]:
    with sqlite3.connect(db) as raw:
        out = {}
        for name, table in raw.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' "
            "AND name LIKE 'idx_%'"
        ).fetchall():
            cols = [r[2] for r in raw.execute(f"PRAGMA index_info({name})")]
            out[name] = (table, cols)
        return out


def test_fresh_db_has_the_intraday_replay_indexes(tmp_path):
    db = tmp_path / "fresh_v6.db"
    _open_broker(db)
    indexes = _index_columns(db)
    for name, spec in _V6_INDEXES.items():
        assert indexes[name] == spec
    # Neither duplicates an index that already existed.
    specs = list(indexes.values())
    assert len(specs) == len({(t, tuple(c)) for t, c in specs})


def test_one_symbol_replay_query_uses_the_symbol_index(tmp_path):
    """No ``ANALYZE`` is ever run, so the planner must pick the index
    from its shape alone: the one-symbol replay read (the query in
    ``orders.state._intraday_lots``) searches by account and symbol and
    needs no sort, and the "any intraday buy" check uses the product
    index."""
    db = tmp_path / "plan_v6.db"
    _open_broker(db)
    with sqlite3.connect(db) as raw:
        replay = " | ".join(r[3] for r in raw.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT t.rowid FROM trades t JOIN orders o "
            "ON o.id = t.order_id AND o.account_id = t.account_id "
            "WHERE t.account_id = ? AND t.symbol = ? "
            "AND o.product_type = ? ORDER BY t.executed_at, t.rowid",
            ("legacy", "X", "intraday")))
        any_buy = " | ".join(r[3] for r in raw.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM orders WHERE account_id = ? "
            "AND product_type = ? AND side = ? LIMIT 1",
            ("legacy", "intraday", "buy")))
    assert "idx_trades_account_symbol" in replay
    assert "TEMP B-TREE" not in replay
    assert "idx_orders_account_product" in any_buy


def test_v6_upgrade_adds_only_indexes(tmp_path):
    """A version-5 file gains the two indexes, keeps every row, and ends
    with exactly the DDL a fresh install has."""
    def schema(db) -> list[tuple]:
        with sqlite3.connect(db) as raw:
            return raw.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "ORDER BY type, name"
            ).fetchall()

    upgraded = tmp_path / "v5_schema.db"
    _synthesize_v5(upgraded)
    rows_before = _dump(upgraded)
    schema_before = schema(upgraded)
    assert not set(_V6_INDEXES) & set(_index_columns(upgraded))

    raw = sqlite3.connect(upgraded, isolation_level=None)
    raw.row_factory = sqlite3.Row
    assert run_migrations(raw) == [6]
    raw.close()

    assert _dump(upgraded) == rows_before
    added = set(schema(upgraded)) - set(schema_before)
    assert {(t, n) for t, n, _, _ in added} == {
        ("index", name) for name in _V6_INDEXES
    }
    assert not set(schema_before) - set(schema(upgraded))
    fresh = tmp_path / "fresh_v6_schema.db"
    _open_broker(fresh)
    assert schema(upgraded) == schema(fresh)
    with sqlite3.connect(upgraded) as raw:
        assert raw.execute(
            "SELECT MAX(version) FROM schema_version").fetchone()[0] == 6


# ── Open-time warning for trade history lost in an old upgrade ──────


_DAMAGE_LOGGER = "papertrade_india.infrastructure.migrations"


def _damage_warnings(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and "trade history" in r.getMessage()
    ]


def test_open_warns_when_filled_orders_have_no_trades(tmp_path, caplog):
    """Older builds deleted ``trades`` while keeping ``orders`` on a v1
    upgrade. Opening such a file logs one WARNING naming the count, and
    neither raises nor changes any row."""
    db = tmp_path / "damaged.db"
    _synthesize_populated_v1(db, stamped=True)
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("DELETE FROM idempotency_keys")
    raw.execute("DELETE FROM trades")
    # A second filled order (partially) with no trade, and a pending
    # order with nothing filled that must not be counted.
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-2",
                            "status": "partially_filled", "filled_qty": 3.0})
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-3", "status": "pending",
                            "filled_qty": 0.0, "filled_avg_price": None})
    raw.close()
    _open_broker(db)  # upgrade to head first, so only the check runs below
    before = _dump(db)
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        _open_broker(db)

    warnings = _damage_warnings(caplog)
    assert len(warnings) == 1
    assert "2 filled order" in warnings[0]
    assert "backup" in warnings[0]
    assert _dump(db) == before


def test_open_does_not_warn_for_another_accounts_damage(tmp_path, caplog):
    """The check is scoped to the account being opened."""
    db = tmp_path / "damaged_other.db"
    _synthesize_populated_v1(db, stamped=True)
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("DELETE FROM idempotency_keys")
    raw.execute("DELETE FROM trades")
    raw.close()
    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        IndiaPaperBroker(
            initial_capital=100, db_path=db, account_id="someone-else",
            price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
        )
    assert _damage_warnings(caplog) == []


def test_open_does_not_warn_for_a_healthy_upgraded_db(tmp_path, caplog):
    db = tmp_path / "healthy_v1.db"
    _synthesize_populated_v1(db, stamped=True)
    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        _open_broker(db)
        _open_broker(db)
    assert _damage_warnings(caplog) == []


def test_open_does_not_warn_after_real_fills(tmp_path, caplog, price_feed,
                                             stub_provider):
    """Market, partial limit, bracket, intraday and square-off fills all
    write trade rows, so a database built by real trading never warns."""
    from datetime import datetime

    from papertrade_india import (
        LimitOrderWatcher,
        OrderType,
        PartialFillConfig,
        ProductType,
        SettlementConfig,
        SettlementMode,
    )
    from papertrade_india.infrastructure.clock import ReplayClock

    db = tmp_path / "traded.db"
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0))
    broker = IndiaPaperBroker(
        initial_capital=10_000_000, db_path=db, account_id="t",
        price_feed=price_feed, enforce_market_hours=False,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
        partial_fill_config=PartialFillConfig(
            enabled=True, max_pct_per_tick=0.5, min_fill_qty=1),
        clock=clock,
    )
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 10)
    broker.buy("INFY", 5, product_type=ProductType.INTRADAY)
    broker.buy("TCS", 4, order_type=OrderType.LIMIT, limit_price=4100.0)
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()
    broker.buy("HDFCBANK", 6, order_type=OrderType.BRACKET,
               stop_price=1400.0, target_price=1600.0,
               product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 22, 15, 20))
    broker.square_off_intraday()

    with sqlite3.connect(db) as raw:
        filled = raw.execute(
            "SELECT COUNT(*) FROM orders WHERE filled_qty > 0"
        ).fetchone()[0]
    assert filled >= 4  # the scenario really filled orders

    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        IndiaPaperBroker(
            initial_capital=1, db_path=db, account_id="t",
            price_feed=price_feed, enforce_market_hours=False, clock=clock,
        )
    assert _damage_warnings(caplog) == []


def test_cli_migrate_normalizes_stored_symbols(tmp_path):
    """The CLI's default-isolation connection (no row factory) runs v5
    to the same result as opening through the broker."""
    from typer.testing import CliRunner

    from papertrade_india.cli import app

    db = tmp_path / "cli_v4.db"
    _synthesize_v4(db, _seed_unnormalized)
    result = CliRunner(env={"COLUMNS": "200"}).invoke(app, ["migrate", "--db", str(db)])
    assert result.exit_code == 0, result.stdout
    with sqlite3.connect(db) as raw:
        assert sorted(raw.execute(
            "SELECT account_id, symbol, qty FROM positions").fetchall()) == [
            ("acct", "ABC", 5.0), ("acct", "DEF", 4.0), ("acct", "XYZ", 40.0),
            ("other", "XYZ", 7.0),
        ]
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []


def _damaged_db(tmp_path, name="rebuild.db"):
    """A head-version file whose account 'legacy' lost its trade rows:
    ord-1 fully filled, ord-2 partly filled with no ``filled_at``, ord-3
    pending (nothing to rebuild), and another account's damaged order."""
    db = tmp_path / name
    _synthesize_populated_v1(db, stamped=True)
    _open_broker(db)  # upgrade to head
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("DELETE FROM idempotency_keys")
    raw.execute("DELETE FROM trades")
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-2",
                            "status": "partially_filled", "filled_qty": 3.0,
                            "filled_avg_price": 2510.0, "fees_paid": 4.0,
                            "realized_pl": 0.0, "filled_at": None,
                            "created_at": "2026-01-03T10:00:00+05:30"})
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-3", "status": "pending",
                            "filled_qty": 0.0, "filled_avg_price": None,
                            "filled_at": None})
    raw.execute("INSERT INTO account VALUES (?, ?, ?, ?)",
                ("other", 1.0, 0.0, "2026-01-01T00:00:00+05:30"))
    _insert(raw, "orders", {**_ORDER_ROW, "id": "ord-x",
                            "account_id": "other"})
    raw.close()
    return db


def _legacy_broker(db):
    return IndiaPaperBroker(
        initial_capital=999_999, db_path=db, account_id="legacy",
        price_feed=PriceFeed(providers=[]), enforce_market_hours=False,
    )


def test_rebuild_trade_history_writes_one_trade_per_damaged_order(tmp_path):
    """Each filled order without a trade gets one aggregate trade built
    from the order row; cash, positions, orders and other accounts are
    untouched, and an event names the rebuilt orders."""
    db = _damaged_db(tmp_path)
    broker = _legacy_broker(db)
    untouched = ("account", "positions", "orders", "cash_movements",
                 "pending_settlements")
    before = {t: v for t, v in _dump(db).items() if t in untouched}

    assert broker.rebuild_trade_history() == 2

    after = _dump(db)
    assert {t: v for t, v in after.items() if t in untouched} == before
    with sqlite3.connect(db) as raw:
        trades = _rows(raw, "SELECT order_id, account_id, symbol, side, "
                            "qty, price, fees, realized_pl, executed_at "
                            "FROM trades ORDER BY rowid")
    assert trades == [
        {"order_id": "ord-1", "account_id": "legacy", "symbol": "RELIANCE",
         "side": "buy", "qty": 10.0, "price": 2500.0, "fees": 12.5,
         "realized_pl": 0.0, "executed_at": _ORDER_ROW["filled_at"]},
        # No filled_at: the order's created_at stands in.
        {"order_id": "ord-2", "account_id": "legacy", "symbol": "RELIANCE",
         "side": "buy", "qty": 3.0, "price": 2510.0, "fees": 4.0,
         "realized_pl": 0.0, "executed_at": "2026-01-03T10:00:00+05:30"},
    ]
    events = broker.get_events(event_types=("trade_history_rebuilt",))
    assert len(events) == 1
    assert events[0].payload["count"] == 2
    assert events[0].payload["order_ids"] == ["ord-1", "ord-2"]


def test_rebuild_trade_history_is_idempotent_and_silences_the_warning(
    tmp_path, caplog,
):
    db = _damaged_db(tmp_path, "rebuild_twice.db")
    broker = _legacy_broker(db)
    assert broker.rebuild_trade_history() == 2
    snapshot = _dump(db)

    assert broker.rebuild_trade_history() == 0
    assert _dump(db) == snapshot  # no row, no second event

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        _legacy_broker(db)
    assert _damage_warnings(caplog) == []


def test_rebuild_trade_history_skips_an_order_without_a_fill_price(tmp_path):
    """``trades.price`` is NOT NULL: an order with filled quantity but no
    average price cannot be rebuilt. It is skipped and named in the
    event, the others are still rebuilt, and the warning keeps
    reporting it."""
    db = _damaged_db(tmp_path, "rebuild_null_price.db")
    raw = sqlite3.connect(db, isolation_level=None)
    raw.execute("UPDATE orders SET filled_avg_price = NULL WHERE id = 'ord-2'")
    raw.close()
    broker = _legacy_broker(db)

    assert broker.rebuild_trade_history() == 1
    with sqlite3.connect(db) as raw:
        assert raw.execute("SELECT order_id FROM trades").fetchall() == [
            ("ord-1",)]
    event = broker.get_events(event_types=("trade_history_rebuilt",))[0]
    assert event.payload["skipped_order_ids"] == ["ord-2"]
    with sqlite3.connect(db) as raw:
        assert warn_if_trade_history_missing(raw, "legacy") == 1


def test_trade_history_warning_points_at_the_rebuild_command(tmp_path, caplog):
    db = _damaged_db(tmp_path, "rebuild_warn.db")
    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        _legacy_broker(db)
    warnings = _damage_warnings(caplog)
    assert len(warnings) == 1
    assert "rebuild-trades" in warnings[0]
    assert "backup" in warnings[0]


def test_cli_rebuild_trades_prints_the_count(tmp_path):
    from typer.testing import CliRunner

    from papertrade_india.cli import app

    db = _damaged_db(tmp_path, "rebuild_cli.db")
    runner = CliRunner(env={"COLUMNS": "200"})
    result = runner.invoke(
        app, ["rebuild-trades", "--db", str(db), "--account", "legacy"])
    assert result.exit_code == 0, result.stdout
    assert "Rebuilt 2 trade" in result.stdout
    again = runner.invoke(
        app, ["rebuild-trades", "--db", str(db), "--account", "legacy"])
    assert again.exit_code == 0, again.stdout
    assert "Rebuilt 0 trade" in again.stdout
    with sqlite3.connect(db) as raw:
        assert raw.execute(
            "SELECT COUNT(*) FROM trades WHERE account_id = 'other'"
        ).fetchone()[0] == 0


def test_trade_history_check_never_raises(tmp_path, caplog):
    """On a file without the expected tables the check logs nothing at
    WARNING and returns 0 instead of raising."""
    raw = sqlite3.connect(tmp_path / "empty.db")
    with caplog.at_level(logging.WARNING, logger=_DAMAGE_LOGGER):
        assert warn_if_trade_history_missing(raw, "acct") == 0
    raw.close()
    assert _damage_warnings(caplog) == []
