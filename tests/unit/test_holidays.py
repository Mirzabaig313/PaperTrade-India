"""Hermetic tests for the Upstox holiday provider + calendar wiring.

Inject API rows so there's no network/disk I/O.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from papertrade_india import NSECalendar, UpstoxHolidayProvider

# Shape mirrors the real /v2/market/holidays response rows.
_ROWS = [
    {
        "date": "2026-01-26",
        "description": "Republic Day",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "BSE", "NFO"],
    },
    {
        "date": "2026-03-06",
        "description": "BSE-only settlement day (example)",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["BSE"],  # NSE open this day
    },
    {
        "date": "2026-11-08",
        "description": "Diwali Muhurat (special session)",
        "holiday_type": "SPECIAL",
        "closed_exchanges": [],  # neither fully closed
    },
]


def test_closed_dates_filters_by_exchange() -> None:
    nse = UpstoxHolidayProvider(exchange="NSE", rows=_ROWS)
    assert nse.closed_dates() == {date(2026, 1, 26)}

    bse = UpstoxHolidayProvider(exchange="BSE", rows=_ROWS)
    assert bse.closed_dates() == {date(2026, 1, 26), date(2026, 3, 6)}


def test_bad_date_is_skipped() -> None:
    rows = [{"date": "not-a-date", "closed_exchanges": ["NSE"]}]
    assert UpstoxHolidayProvider(rows=rows).closed_dates() == set()


def test_calendar_uses_live_provider() -> None:
    provider = UpstoxHolidayProvider(exchange="NSE", rows=_ROWS)
    cal = NSECalendar(holiday_provider=provider)
    # Republic Day 2026 is a Monday — a weekday that must now be a holiday.
    assert cal.is_holiday(date(2026, 1, 26))
    assert not cal.is_trading_day(date(2026, 1, 26))
    # A normal weekday remains a trading day.
    assert cal.is_trading_day(date(2026, 1, 27))


def test_calendar_survives_provider_failure() -> None:
    class _Boom:
        def closed_dates(self):
            raise RuntimeError("api down")

    # Must not raise — bundled JSON remains the floor.
    cal = NSECalendar(holiday_provider=_Boom())
    assert cal.is_trading_day(date(2026, 1, 27))


def test_default_calendar_is_offline() -> None:
    # No provider → no network, bundled JSON only (hermetic default).
    cal = NSECalendar()
    assert isinstance(cal.is_trading_day(date(2026, 1, 27)), bool)


# ── Venue-aware calendar ─────────────────────────────────────────

_BSE_ONLY = date(2026, 3, 6)  # a Friday; BSE-only in the fixture rows


def _write(d: Path, name: str, days: list[date]) -> None:
    (d / name).write_text(json.dumps({"holidays": [x.isoformat() for x in days]}))


def test_bse_calendar_reads_bse_holiday_files(tmp_path: Path) -> None:
    _write(tmp_path, "nse_holidays_2026.json", [date(2026, 1, 26)])
    _write(tmp_path, "bse_holidays_2026.json", [date(2026, 1, 26), _BSE_ONLY])
    nse = NSECalendar(holidays_dir=tmp_path)
    bse = NSECalendar(holidays_dir=tmp_path, exchange="BSE")
    assert nse.is_trading_day(_BSE_ONLY)
    assert not bse.is_trading_day(_BSE_ONLY)
    assert not bse.is_trading_day(date(2026, 1, 26))


def test_bse_calendar_without_bse_files_falls_back_to_nse_list(tmp_path: Path) -> None:
    _write(tmp_path, "nse_holidays_2026.json", [date(2026, 1, 26)])
    bse = NSECalendar(holidays_dir=tmp_path, exchange="BSE")
    assert bse.exchange == "BSE"
    assert not bse.is_trading_day(date(2026, 1, 26))
    assert bse.is_trading_day(_BSE_ONLY)


def test_injected_holidays_are_added_and_survive_reload(tmp_path: Path) -> None:
    _write(tmp_path, "nse_holidays_2026.json", [])
    bse = NSECalendar(holidays_dir=tmp_path, exchange="BSE", holidays={_BSE_ONLY})
    assert not bse.is_trading_day(_BSE_ONLY)
    bse.reload()
    assert not bse.is_trading_day(_BSE_ONLY)


def test_bse_calendar_with_live_bse_provider(tmp_path: Path) -> None:
    _write(tmp_path, "nse_holidays_2026.json", [])
    provider = UpstoxHolidayProvider(exchange="BSE", rows=_ROWS)
    bse = NSECalendar(holidays_dir=tmp_path, exchange="BSE", holiday_provider=provider)
    assert not bse.is_trading_day(_BSE_ONLY)


def test_nse_default_calendar_unchanged() -> None:
    # Bundled NSE data still loads by default (Republic Day 2026).
    cal = NSECalendar()
    assert cal.exchange == "NSE"
    assert not cal.is_trading_day(date(2026, 1, 26))
