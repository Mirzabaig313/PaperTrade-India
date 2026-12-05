"""Unit tests for the settlement engine + auto-square-off logic."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time

import pytest

from papertrade_india import (
    SettlementConfig,
    SettlementEngine,
    SettlementMode,
)
from papertrade_india.execution.settlement import (
    SETTLEMENT_TABLE_SQL,
    _next_business_day,
)


@pytest.fixture()
def conn() -> sqlite3.Connection:
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.execute("""
        CREATE TABLE account (
            account_id TEXT PRIMARY KEY, cash REAL, realized_pl_total REAL,
            created_at TEXT
        )
    """)
    raw.execute(
        "INSERT INTO account VALUES (?, ?, ?, ?)",
        ("A", 100_000.0, 0.0, datetime.now().isoformat()),
    )
    for stmt in SETTLEMENT_TABLE_SQL.split(";"):
        s = stmt.strip()
        if s:
            raw.execute(s)
    return raw


def test_next_business_day_skips_weekend() -> None:
    friday = date(2026, 5, 22)
    assert _next_business_day(friday) == date(2026, 5, 25)  # Mon
    saturday = date(2026, 5, 23)
    assert _next_business_day(saturday) == date(2026, 5, 25)


def test_t_plus_0_mode_does_nothing(conn: sqlite3.Connection) -> None:
    eng = SettlementEngine(SettlementConfig(mode=SettlementMode.T_PLUS_0))
    sid = eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=1000,
        trade_date=date(2026, 5, 22), now=datetime.now(),
    )
    assert sid is None
    rows = conn.execute("SELECT COUNT(*) AS n FROM pending_settlements").fetchone()
    assert rows["n"] == 0


def test_enqueue_and_settle_t_plus_1(conn: sqlite3.Connection) -> None:
    eng = SettlementEngine(SettlementConfig(mode=SettlementMode.T_PLUS_1))
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=1000,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 15, 30),
    )

    pending = eng.list_pending(conn, "A")
    assert len(pending) == 1
    assert pending[0].settle_on == date(2026, 5, 25)
    assert pending[0].status == "pending"

    # Settling on T (trade date) doesn't trip the row.
    n = eng.settle_due(conn, "A", as_of=date(2026, 5, 22))
    assert n == 0

    # Settling on T+1 rolls it.
    n = eng.settle_due(conn, "A", as_of=date(2026, 5, 25))
    assert n == 1
    pending_after = eng.list_pending(conn, "A")
    assert len(pending_after) == 0


def test_deliverable_qty_subtracts_in_flight_buys(
    conn: sqlite3.Connection,
) -> None:
    eng = SettlementEngine(SettlementConfig(mode=SettlementMode.T_PLUS_1))
    # User bought 30 shares today (T+1 in flight).
    eng.enqueue_buy(
        conn, account_id="A", symbol="X", qty=30,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 10, 0),
    )
    # Also sold 10 (these are not in_flight buys, so don't subtract).
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=500,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 11, 0),
    )

    # Position qty (caller-supplied) = 100.
    sellable = eng.deliverable_qty(
        conn, account_id="A", symbol="X",
        position_qty=100, as_of=date(2026, 5, 22),
    )
    assert sellable == 70  # 100 - 30 in_flight


def test_deliverable_qty_t_plus_0_returns_position(
    conn: sqlite3.Connection,
) -> None:
    eng = SettlementEngine(SettlementConfig(mode=SettlementMode.T_PLUS_0))
    sellable = eng.deliverable_qty(
        conn, account_id="A", symbol="X",
        position_qty=50, as_of=date(2026, 5, 22),
    )
    assert sellable == 50


def test_is_square_off_time() -> None:
    eng = SettlementEngine(SettlementConfig(
        auto_square_off_at=time(15, 15),
        auto_square_off_enabled=True,
    ))
    assert not eng.is_square_off_time(datetime(2026, 5, 22, 15, 14))
    assert eng.is_square_off_time(datetime(2026, 5, 22, 15, 15))
    assert eng.is_square_off_time(datetime(2026, 5, 22, 15, 30))


def test_is_square_off_time_disabled() -> None:
    eng = SettlementEngine(SettlementConfig(auto_square_off_enabled=False))
    assert not eng.is_square_off_time(datetime(2026, 5, 22, 15, 30))


# ── Holiday-aware settlement dates ────────────────────────────────────


def _calendar(tmp_path, holidays=(), exchange="NSE"):
    """A calendar that knows only the holidays given here (an empty
    holiday directory, so no bundled data leaks in)."""
    from papertrade_india import NSECalendar

    empty = tmp_path / "no-holiday-files"
    empty.mkdir(exist_ok=True)
    return NSECalendar(
        holidays_dir=empty, exchange=exchange, holidays=list(holidays),
    )


def _t1_engine(calendar=None) -> SettlementEngine:
    return SettlementEngine(
        SettlementConfig(mode=SettlementMode.T_PLUS_1), calendar=calendar,
    )


def test_engine_without_calendar_skips_weekends_only() -> None:
    eng = _t1_engine()
    assert eng.calendar is None
    assert eng.settlement_date(date(2026, 5, 22)) == date(2026, 5, 25)
    # A weekday is the next weekday, whatever the exchange's holidays.
    assert eng.settlement_date(date(2026, 6, 2)) == date(2026, 6, 3)


def test_friday_sale_settles_monday_with_a_calendar(
    conn: sqlite3.Connection, tmp_path,
) -> None:
    eng = _t1_engine(_calendar(tmp_path))
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=1, cash_credit=100,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 11, 0),
    )
    assert eng.list_pending(conn, "A")[0].settle_on == date(2026, 5, 25)


def test_sale_before_a_holiday_settles_on_the_next_trading_day(
    conn: sqlite3.Connection, tmp_path,
) -> None:
    # Wednesday 3 June is a (fixture) holiday: Tuesday's sale settles
    # Thursday, not on the holiday.
    eng = _t1_engine(_calendar(tmp_path, [date(2026, 6, 3)]))
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=1, cash_credit=100,
        trade_date=date(2026, 6, 2), now=datetime(2026, 6, 2, 11, 0),
    )
    assert eng.list_pending(conn, "A")[0].settle_on == date(2026, 6, 4)


def test_friday_sale_before_a_monday_holiday_settles_tuesday(
    conn: sqlite3.Connection, tmp_path,
) -> None:
    eng = _t1_engine(_calendar(tmp_path, [date(2026, 6, 8)]))
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=1, cash_credit=100,
        trade_date=date(2026, 6, 5), now=datetime(2026, 6, 5, 11, 0),
    )
    assert eng.list_pending(conn, "A")[0].settle_on == date(2026, 6, 9)


def test_buy_before_a_holiday_is_undeliverable_until_after_it(
    conn: sqlite3.Connection, tmp_path,
) -> None:
    eng = _t1_engine(_calendar(tmp_path, [date(2026, 6, 3)]))
    eng.enqueue_buy(
        conn, account_id="A", symbol="X", qty=10,
        trade_date=date(2026, 6, 2), now=datetime(2026, 6, 2, 11, 0),
    )
    assert eng.unsettled_buy_qty(conn, "A", "X", date(2026, 6, 3)) == 10
    assert eng.unsettled_buy_qty(conn, "A", "X", date(2026, 6, 4)) == 0


def test_set_calendar_binds_a_calendar_after_construction(tmp_path) -> None:
    eng = _t1_engine()
    cal = _calendar(tmp_path, [date(2026, 6, 3)])
    eng.set_calendar(cal)
    assert eng.calendar is cal
    assert eng.settlement_date(date(2026, 6, 2)) == date(2026, 6, 4)


def test_existing_pending_rows_keep_their_written_date(
    conn: sqlite3.Connection, tmp_path,
) -> None:
    eng = _t1_engine()
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=1, cash_credit=100,
        trade_date=date(2026, 6, 2), now=datetime(2026, 6, 2, 11, 0),
    )
    eng.set_calendar(_calendar(tmp_path, [date(2026, 6, 3)]))
    assert eng.list_pending(conn, "A")[0].settle_on == date(2026, 6, 3)


# ── Unsettled sale proceeds ───────────────────────────────────────────


def test_unsettled_sell_cash_counts_pending_sells_only(
    conn: sqlite3.Connection,
) -> None:
    eng = _t1_engine()
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=995.5,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 11, 0),
    )
    eng.enqueue_sell(
        conn, account_id="A", symbol="Y", qty=1, cash_credit=4.5,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 12, 0),
    )
    # A buy row never counts, even one carrying a cash amount.
    eng.enqueue_buy(
        conn, account_id="A", symbol="X", qty=5,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 13, 0),
    )
    conn.execute("UPDATE pending_settlements SET cash_delta = 7 "
                 "WHERE side = 'buy'")
    assert eng.unsettled_sell_cash(conn, "A", date(2026, 5, 22)) == (
        pytest.approx(1000.0)
    )
    # Not yet rolled, but its settlement date has come: no longer unsettled.
    assert eng.unsettled_sell_cash(conn, "A", date(2026, 5, 25)) == 0.0
    assert eng.unsettled_sell_cash(conn, "OTHER", date(2026, 5, 22)) == 0.0


def test_unsettled_sell_cash_ignores_settled_rows(
    conn: sqlite3.Connection,
) -> None:
    eng = _t1_engine()
    eng.enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=1000,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 11, 0),
    )
    eng.settle_due(conn, "A", as_of=date(2026, 5, 25))
    # Even read with an earlier date, a settled row is not unsettled.
    assert eng.unsettled_sell_cash(conn, "A", date(2026, 5, 22)) == 0.0


def test_unsettled_sell_cash_is_zero_in_t_plus_0(
    conn: sqlite3.Connection,
) -> None:
    # A row left by an earlier T+1 run is not counted once the account
    # is reopened in T+0 mode (the same rule as unsettled buy shares).
    _t1_engine().enqueue_sell(
        conn, account_id="A", symbol="X", qty=10, cash_credit=1000,
        trade_date=date(2026, 5, 22), now=datetime(2026, 5, 22, 11, 0),
    )
    eng = SettlementEngine(SettlementConfig(mode=SettlementMode.T_PLUS_0))
    assert eng.unsettled_sell_cash(conn, "A", date(2026, 5, 22)) == 0.0


# ── Account fields ────────────────────────────────────────────────────


def test_account_defaults_keep_old_constructor_calls_working() -> None:
    from papertrade_india.domain.models import Account

    a = Account(
        account_id="A", equity=100.0, cash=100.0, portfolio_value=0.0,
        buying_power=100.0, realized_pl_total=0.0, unrealized_pl_total=0.0,
    )
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == 100.0


def test_account_settled_cash_never_below_zero() -> None:
    from papertrade_india.domain.models import Account

    a = Account(
        account_id="A", equity=100.0, cash=100.0, portfolio_value=0.0,
        buying_power=100.0, realized_pl_total=0.0, unrealized_pl_total=0.0,
        unsettled_cash=250.0,
    )
    assert a.settled_cash == 0.0
    b = Account(
        account_id="A", equity=100.0, cash=100.0, portfolio_value=0.0,
        buying_power=100.0, realized_pl_total=0.0, unrealized_pl_total=0.0,
        unsettled_cash=40.0,
    )
    assert b.settled_cash == pytest.approx(60.0)
