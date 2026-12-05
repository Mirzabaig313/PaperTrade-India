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


# ── Coverage: which years have a complete list ────────────────────────


def _write_year(
    tmp_path: Path, name: str, year: int, days: list[date], *, complete: bool = True,
) -> None:
    (tmp_path / name).write_text(json.dumps({
        "year": year,
        "complete": complete,
        "holidays": [d.isoformat() for d in days],
    }))


def test_bse_borrows_nse_dates_only_for_years_it_has_no_file_for(
    tmp_path: Path,
) -> None:
    _write_year(tmp_path, "nse_holidays_2026.json", 2026, [date(2026, 1, 26)])
    _write_year(tmp_path, "nse_holidays_2027.json", 2027, [date(2027, 1, 26)])
    _write_year(
        tmp_path, "bse_holidays_2026.json", 2026, [date(2026, 3, 3)],
    )

    bse = NSECalendar(holidays_dir=tmp_path, exchange="BSE")

    # 2026 comes from the BSE file alone; the NSE-only date is a trading day.
    assert bse.is_holiday(date(2026, 3, 3))
    assert not bse.is_holiday(date(2026, 1, 26))
    # 2027 has no BSE file, so the NSE dates stand in.
    assert bse.is_holiday(date(2027, 1, 26))
    assert bse.covered_years == {2026, 2027}


def test_placeholder_year_is_not_covered_and_warns_once(
    tmp_path: Path, caplog,  # noqa: ANN001
) -> None:
    import logging

    _write_year(tmp_path, "nse_holidays_2026.json", 2026, [date(2026, 1, 26)])
    _write_year(
        tmp_path, "nse_holidays_2027.json", 2027, [date(2027, 1, 26)],
        complete=False,
    )
    cal = NSECalendar(holidays_dir=tmp_path)
    assert cal.covered_years == {2026}

    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        assert cal.is_trading_day(date(2026, 3, 2))          # covered: quiet
        assert not cal.is_trading_day(date(2027, 1, 26))     # known date still closed
        assert cal.is_trading_day(date(2027, 3, 2))
        assert cal.is_trading_day(date(2028, 3, 1))          # no file at all

    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "2027" in messages[0]
    assert "2028" in messages[1]


def test_reload_lets_an_incomplete_year_warn_again(
    tmp_path: Path, caplog,  # noqa: ANN001
) -> None:
    import logging

    _write_year(
        tmp_path, "nse_holidays_2027.json", 2027, [date(2027, 1, 26)],
        complete=False,
    )
    cal = NSECalendar(holidays_dir=tmp_path)
    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        cal.is_trading_day(date(2027, 3, 2))
        cal.reload()
        cal.is_trading_day(date(2027, 3, 2))
    assert len([r for r in caplog.records if "2027" in r.getMessage()]) == 2


def test_live_provider_dates_cover_their_year(tmp_path: Path, caplog) -> None:  # noqa: ANN001
    import logging

    provider = UpstoxHolidayProvider(
        rows=[{"date": "2028-01-26", "closed_exchanges": ["NSE"]}],
    )
    cal = NSECalendar(holidays_dir=tmp_path, holiday_provider=provider)
    assert 2028 in cal.covered_years

    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        assert cal.is_trading_day(date(2028, 3, 1))
    assert not [r for r in caplog.records if "holiday list" in r.getMessage()]


def test_bundled_files_say_which_years_are_complete() -> None:
    nse = NSECalendar()
    bse = NSECalendar(exchange="BSE")

    assert 2026 in nse.covered_years
    assert 2026 in bse.covered_years
    # The 2027 file is a placeholder until the exchange publishes that year.
    assert 2027 not in nse.covered_years
    assert 2027 not in bse.covered_years
    # The two equity segments close together in 2026.
    assert {d for d in nse._holidays if d.year == 2026} == {
        d for d in bse._holidays if d.year == 2026
    }
    assert len({d for d in nse._holidays if d.year == 2026}) == 16


def test_caller_supplied_holidays_cover_their_year(tmp_path: Path, caplog) -> None:  # noqa: ANN001
    import logging

    cal = NSECalendar(holidays_dir=tmp_path, holidays={date(2029, 1, 26)})
    assert 2029 in cal.covered_years

    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        assert not cal.is_trading_day(date(2029, 1, 26))
        assert cal.is_trading_day(date(2029, 3, 1))
        assert cal.is_trading_day(date(2030, 3, 1))   # not supplied: warns
    messages = [r.getMessage() for r in caplog.records
                if "holiday list" in r.getMessage()]
    assert len(messages) == 1
    assert "2030" in messages[0]


def test_caller_supplied_years_stay_covered_after_reload(tmp_path: Path) -> None:
    cal = NSECalendar(holidays_dir=tmp_path, holidays={date(2029, 1, 26)})
    cal.reload()
    assert 2029 in cal.covered_years
    assert cal.is_holiday(date(2029, 1, 26))


def test_live_provider_dates_and_years_survive_reload(tmp_path: Path) -> None:
    class _Counting:
        calls = 0

        def closed_dates(self):
            self.calls += 1
            return {date(2028, 1, 26)}

    provider = _Counting()
    cal = NSECalendar(holidays_dir=tmp_path, holiday_provider=provider)
    cal.reload()
    assert 2028 in cal.covered_years
    assert cal.is_holiday(date(2028, 1, 26))
    assert provider.calls == 1  # reload re-reads files, not the provider
