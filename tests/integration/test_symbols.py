"""Tests for the symbol master + broker integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from papertrade_india import (
    Exchange,
    IndiaPaperBroker,
    SymbolDelisted,
    SymbolMaster,
    SymbolNotFound,
)

pytestmark = pytest.mark.integration


# ── SymbolMaster in isolation ─────────────────────────────────────────


def test_upsert_and_get(broker):
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "FOO", Exchange.NSE, name="Foo Corp", lot_size=5)
    with broker.persistence.read() as conn:
        e = sm.get(conn, "FOO", Exchange.NSE)
    assert e is not None
    assert e.symbol == "FOO"
    assert e.name == "Foo Corp"
    assert e.lot_size == 5
    assert e.delisted_at is None


def test_upsert_overwrites(broker):
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "BAR", Exchange.NSE, name="v1")
        sm.upsert(conn, "BAR", Exchange.NSE, name="v2")
    with broker.persistence.read() as conn:
        e = sm.get(conn, "BAR", Exchange.NSE)
    assert e.name == "v2"


def test_delist_and_relist(broker):
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "BAZ", Exchange.NSE)
        assert sm.delist(conn, "BAZ", Exchange.NSE) is True
    with broker.persistence.read() as conn:
        e = sm.get(conn, "BAZ", Exchange.NSE)
    assert e.delisted_at is not None

    with broker.persistence.transaction() as conn:
        assert sm.relist(conn, "BAZ", Exchange.NSE) is True
    with broker.persistence.read() as conn:
        assert sm.get(conn, "BAZ", Exchange.NSE).delisted_at is None


def test_delist_idempotent(broker):
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "QUX", Exchange.NSE)
        assert sm.delist(conn, "QUX", Exchange.NSE) is True
        # Second call: no row updated (already delisted).
        assert sm.delist(conn, "QUX", Exchange.NSE) is False


def test_list_all_excludes_delisted_by_default(broker):
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "ACTIVE", Exchange.NSE)
        sm.upsert(conn, "DEAD", Exchange.NSE)
        sm.delist(conn, "DEAD", Exchange.NSE)
    with broker.persistence.read() as conn:
        active = sm.list_all(conn, include_delisted=False)
        all_ = sm.list_all(conn, include_delisted=True)
    assert {e.symbol for e in active} == {"ACTIVE"}
    assert {e.symbol for e in all_} == {"ACTIVE", "DEAD"}


# ── Validate behavior ─────────────────────────────────────────────────


def test_lenient_mode_passes_unknown(broker):
    sm = SymbolMaster(strict=False)
    with broker.persistence.read() as conn:
        sm.validate(conn, "NOTREGISTERED", Exchange.NSE)  # no exception


def test_strict_mode_rejects_unknown(broker):
    sm = SymbolMaster(strict=True)
    with broker.persistence.read() as conn, pytest.raises(SymbolNotFound):
        sm.validate(conn, "NOTREGISTERED", Exchange.NSE)


def test_delisted_always_rejected(broker):
    sm = SymbolMaster(strict=False)
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "OLD", Exchange.NSE)
        sm.delist(conn, "OLD", Exchange.NSE)
    with broker.persistence.read() as conn, pytest.raises(SymbolDelisted):
        sm.validate(conn, "OLD", Exchange.NSE)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("variant", ["xyz", " XYZ ", "Xyz", "\tXYZ\n"])
def test_delisted_verdict_ignores_case_and_whitespace(broker, strict, variant):
    """Case or whitespace must not turn a delisted symbol into an
    unknown one (lenient mode would otherwise wave it through)."""
    sm = SymbolMaster(strict=strict)
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "XYZ", Exchange.NSE)
        sm.delist(conn, "XYZ", Exchange.NSE)
    with broker.persistence.read() as conn, pytest.raises(SymbolDelisted):
        sm.validate(conn, variant, Exchange.NSE)


def test_master_writes_and_reads_one_normalized_identity(broker):
    """A symbol written in one spelling is the same row in another."""
    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, " abc ", Exchange.NSE, lot_size=5)
        assert sm.delist(conn, "Abc", Exchange.NSE) is True
    with broker.persistence.read() as conn:
        e = sm.get(conn, "ABC", Exchange.NSE)
        all_ = sm.list_all(conn, include_delisted=True)
    assert e is not None
    assert e.symbol == "ABC"
    assert e.lot_size == 5
    assert e.delisted_at is not None
    assert [x.symbol for x in all_] == ["ABC"]
    with broker.persistence.transaction() as conn:
        assert sm.relist(conn, "abc", Exchange.NSE) is True
    with broker.persistence.read() as conn:
        assert sm.get(conn, " ABC", Exchange.NSE).delisted_at is None


def test_lenient_mode_still_passes_unknown_case_variant(broker):
    """Normalization must not change the verdict for a symbol the
    master has never seen — lenient mode still lets it through."""
    sm = SymbolMaster(strict=False)
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "XYZ", Exchange.NSE)
        sm.delist(conn, "XYZ", Exchange.NSE)
    with broker.persistence.read() as conn:
        sm.validate(conn, " notregistered ", Exchange.NSE)  # no exception


# ── Broker integration ───────────────────────────────────────────────


def test_broker_rejects_delisted_symbol(broker, stub_provider):
    """A delisted symbol can't be bought, even in lenient mode."""
    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "DEAD", Exchange.NSE)
        sm.delist(conn, "DEAD", Exchange.NSE)
    stub_provider.set("DEAD", 100)
    with pytest.raises(SymbolDelisted):
        broker.buy("DEAD", 1)


@pytest.mark.parametrize("variant", ["dead", " DEAD "])
def test_broker_rejects_case_variant_of_delisted_symbol(
    broker, stub_provider, variant,
):
    """A provider that resolves ``dead`` to DEAD must not let the
    lenient master treat the variant as an unknown, tradeable symbol."""
    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "DEAD", Exchange.NSE)
        sm.delist(conn, "DEAD", Exchange.NSE)
    stub_provider.set("DEAD", 100)
    stub_provider.set(variant, 100)  # provider resolves the variant too
    with pytest.raises(SymbolDelisted):
        broker.buy(variant, 1)


def test_broker_strict_mode_rejects_unknown(tmp_path, price_feed, stub_provider):
    """A broker with ``SymbolMaster(strict=True)`` requires registration first."""
    stub_provider.set("RELIANCE", 1000)
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "strict.db",
        account_id="strict",
        price_feed=price_feed,
        symbol_master=SymbolMaster(strict=True),
        enforce_market_hours=False,
    )
    with pytest.raises(SymbolNotFound):
        broker.buy("RELIANCE", 1)


def test_broker_strict_mode_works_after_registration(
    tmp_path, price_feed, stub_provider,
):
    stub_provider.set("RELIANCE", 1000)
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "strict_ok.db",
        account_id="strict",
        price_feed=price_feed,
        symbol_master=SymbolMaster(strict=True),
        enforce_market_hours=False,
    )
    with broker.persistence.transaction() as conn:
        broker.symbol_master.upsert(conn, "RELIANCE", Exchange.NSE)
    broker.buy("RELIANCE", 1)  # passes


# ── CSV bulk-load ────────────────────────────────────────────────────


def test_load_csv(tmp_path, broker):
    csv_path = tmp_path / "u.csv"
    csv_path.write_text("symbol,name,lot_size\nFOO,Foo Inc,1\nBAR,Bar Ltd,5\n")

    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        n = sm.load_csv(conn, csv_path, Exchange.NSE)
    assert n == 2

    with broker.persistence.read() as conn:
        foo = sm.get(conn, "FOO", Exchange.NSE)
        bar = sm.get(conn, "BAR", Exchange.NSE)
    assert foo.name == "Foo Inc"
    assert bar.lot_size == 5


def test_load_bundled_nse_universe_sample(broker):
    """The shipped sample CSV loads cleanly and registers known symbols."""
    csv_path = (
        Path(__file__).resolve().parents[2]
        / "src" / "papertrade_india" / "data" / "nse_universe_sample.csv"
    )
    assert csv_path.exists(), f"sample missing at {csv_path}"

    sm = SymbolMaster()
    with broker.persistence.transaction() as conn:
        n = sm.load_csv(conn, csv_path, Exchange.NSE)
    assert n >= 25  # at least most of the largest 30

    with broker.persistence.read() as conn:
        e = sm.get(conn, "RELIANCE", Exchange.NSE)
    assert e is not None
    assert e.name == "Reliance Industries"


# ── Sync from the exchange instrument master ─────────────────────────

# Upstox exchange-file shapes: ``tick_size`` in paise, ``instrument_type``
# the NSE series / BSE group.
_NSE_RECORDS = [
    {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "SM",
     "trading_symbol": "KCK", "name": "KCK INDUSTRIES LTD",
     "isin": "INE0J1E01027", "instrument_key": "NSE_EQ|INE0J1E01027",
     "lot_size": 2500, "tick_size": 5.0},
    {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "EQ",
     "trading_symbol": "RELIANCE", "name": "RELIANCE INDUSTRIES LTD",
     "isin": "INE002A01018", "instrument_key": "NSE_EQ|INE002A01018",
     "lot_size": 1, "tick_size": 10.0},
]
_BSE_RECORDS = [
    {"segment": "BSE_EQ", "exchange": "BSE", "instrument_type": "M",
     "trading_symbol": "EKENNIS", "name": "Ekennis Software Service Limit",
     "isin": "INE0KCM01010", "instrument_key": "BSE_EQ|INE0KCM01010",
     "lot_size": 800, "tick_size": 1.0},
]


def _instruments(records, exchange="NSE"):
    from papertrade_india.providers.upstox_instruments import UpstoxInstrumentMaster

    return UpstoxInstrumentMaster(records=records, exchange=exchange)


def _sync(target, records, exchange="NSE"):
    from papertrade_india.providers.upstox_instruments import sync_symbols_from_upstox

    return sync_symbols_from_upstox(
        target, exchange=exchange, instruments=_instruments(records, exchange),
    )


def test_sync_writes_official_lot_and_tick_for_nse_and_bse(broker):
    nse = _sync(broker, _NSE_RECORDS, "NSE")
    bse = _sync(broker, _BSE_RECORDS, "BSE")
    assert (nse.added, nse.updated, nse.unchanged) == (2, 0, 0)
    assert (bse.added, bse.updated, bse.unchanged) == (1, 0, 0)

    sm = broker.symbol_master
    with broker.persistence.read() as conn:
        kck = sm.get(conn, "KCK", Exchange.NSE)
        ek = sm.get(conn, "EKENNIS", Exchange.BSE)
        assert sm.get(conn, "EKENNIS", Exchange.NSE) is None
        assert sm.get(conn, "KCK", Exchange.BSE) is None
    assert kck.lot_size == 2500
    assert kck.tick_size == pytest.approx(0.05)
    assert kck.isin == "INE0J1E01027"
    assert kck.name == "KCK INDUSTRIES LTD"
    assert kck.daily_band_pct is None
    assert ek.lot_size == 800
    assert ek.tick_size == pytest.approx(0.01)
    assert ek.isin == "INE0KCM01010"


def test_second_sync_changes_nothing(broker):
    _sync(broker, _NSE_RECORDS)
    with broker.persistence.read() as conn:
        before = [dict(r) for r in conn.execute(
            "SELECT * FROM symbols ORDER BY symbol").fetchall()]
    again = _sync(broker, _NSE_RECORDS)
    assert (again.added, again.updated, again.unchanged) == (0, 0, 2)
    with broker.persistence.read() as conn:
        after = [dict(r) for r in conn.execute(
            "SELECT * FROM symbols ORDER BY symbol").fetchall()]
    assert after == before


def test_sync_updates_changed_lot_and_keeps_band(broker):
    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "KCK", Exchange.NSE, name="Kck", lot_size=1,
                  daily_band_pct=0.05)
    res = _sync(broker, _NSE_RECORDS)
    assert (res.added, res.updated, res.unchanged) == (1, 1, 0)
    with broker.persistence.read() as conn:
        kck = sm.get(conn, "KCK", Exchange.NSE)
    assert kck.lot_size == 2500
    assert kck.daily_band_pct == pytest.approx(0.05)  # not the sync's to set


def test_sync_keeps_delisted_row_delisted(broker):
    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "KCK", Exchange.NSE, lot_size=1)
        sm.delist(conn, "KCK", Exchange.NSE)
    res = _sync(broker, _NSE_RECORDS)
    assert res.updated == 1
    with broker.persistence.read() as conn:
        kck = sm.get(conn, "KCK", Exchange.NSE)
    assert kck.delisted_at is not None
    assert kck.lot_size == 2500
    with broker.persistence.read() as conn, pytest.raises(SymbolDelisted):
        sm.validate(conn, "KCK", Exchange.NSE)


def test_sync_never_overwrites_a_value_with_a_missing_one(broker):
    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        sm.upsert(conn, "KCK", Exchange.NSE, name="Kck Industries",
                  isin="INE0J1E01027", lot_size=2500, tick_size=0.05)
    bare = [{"segment": "NSE_EQ", "instrument_type": "SM",
             "trading_symbol": "KCK", "instrument_key": "NSE_EQ|INE0J1E01027"}]
    res = _sync(broker, bare)
    assert (res.added, res.updated, res.unchanged) == (0, 0, 1)
    with broker.persistence.read() as conn:
        kck = sm.get(conn, "KCK", Exchange.NSE)
    assert (kck.name, kck.isin, kck.lot_size, kck.tick_size) == (
        "Kck Industries", "INE0J1E01027", 2500, 0.05,
    )


def test_sync_does_not_add_a_new_symbol_without_a_lot(broker):
    bare = [{"segment": "NSE_EQ", "instrument_type": "EQ",
             "trading_symbol": "NOLOT", "instrument_key": "NSE_EQ|X"}]
    res = _sync(broker, bare)
    assert (res.added, res.updated, res.unchanged, res.skipped) == (0, 0, 0, 1)
    with broker.persistence.read() as conn:
        assert broker.symbol_master.get(conn, "NOLOT", Exchange.NSE) is None


def test_sync_accepts_a_persistence_as_well_as_a_broker(broker):
    res = _sync(broker.persistence, _BSE_RECORDS, "BSE")
    assert res.added == 1


def test_symbol_master_sync_is_one_transaction(broker):
    from papertrade_india.infrastructure.symbols import SymbolRecord

    def rows():
        yield SymbolRecord(symbol="AAA", lot_size=10)
        raise RuntimeError("feed broke mid-way")

    sm = broker.symbol_master
    with pytest.raises(RuntimeError), broker.persistence.transaction() as conn:
        sm.sync(conn, Exchange.NSE, rows())
    with broker.persistence.read() as conn:
        assert sm.get(conn, "AAA", Exchange.NSE) is None


def test_symbol_master_sync_normalizes_and_ignores_bad_values(broker):
    from papertrade_india.infrastructure.symbols import SymbolRecord

    sm = broker.symbol_master
    with broker.persistence.transaction() as conn:
        res = sm.sync(conn, Exchange.NSE, [
            SymbolRecord(symbol=" kck ", lot_size=2500, tick_size=0.05),
            SymbolRecord(symbol="BAD", lot_size=0, tick_size=-1.0),
            SymbolRecord(symbol="  ", lot_size=5),
        ])
    assert (res.added, res.skipped) == (1, 2)
    with broker.persistence.read() as conn:
        assert sm.get(conn, "KCK", Exchange.NSE).lot_size == 2500
        assert sm.get(conn, "BAD", Exchange.NSE) is None


# ── CLI ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exchange", "records", "first", "symbol", "venue", "lot"),
    [
        ("NSE", _NSE_RECORDS, "Added 2", "KCK", Exchange.NSE, 2500),
        ("BSE", _BSE_RECORDS, "Added 1", "EKENNIS", Exchange.BSE, 800),
    ],
)
def test_cli_sync_symbols_prints_counts(
    tmp_path, monkeypatch, exchange, records, first, symbol, venue, lot,
):
    from typer.testing import CliRunner

    from papertrade_india import cli
    from papertrade_india.infrastructure.persistence import Persistence

    asked: list[str] = []

    def fake_master(ex: str):
        asked.append(ex)
        return _instruments(records, ex)

    monkeypatch.setattr(cli, "_instrument_master", fake_master)
    db = tmp_path / "cli_sync.db"
    runner = CliRunner()
    res = runner.invoke(
        cli.app, ["sync-symbols", "--db", str(db), "--exchange", exchange],
        terminal_width=200,
    )
    assert res.exit_code == 0, res.output
    assert first in " ".join(res.output.split())
    assert asked == [exchange]
    again = runner.invoke(
        cli.app, ["sync-symbols", "--db", str(db), "--exchange", exchange.lower()],
        terminal_width=200,
    )
    assert again.exit_code == 0, again.output
    out = " ".join(again.output.split())  # Rich may wrap long lines
    assert f"Added 0, updated 0, unchanged {len(records)}, skipped 0" in out

    with Persistence(db).read() as conn:
        e = SymbolMaster().get(conn, symbol, venue)
    assert e is not None and e.lot_size == lot


def test_cli_sync_symbols_refuses_unknown_exchange(tmp_path):
    from typer.testing import CliRunner

    from papertrade_india import cli

    res = CliRunner().invoke(
        cli.app,
        ["sync-symbols", "--db", str(tmp_path / "x.db"), "--exchange", "MCX"],
    )
    assert res.exit_code != 0
    assert not (tmp_path / "x.db").exists()


def test_cli_sync_symbols_reports_a_failed_download(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from papertrade_india import cli
    from papertrade_india.providers import ProviderError

    class _Down:
        exchange = "NSE"

        def listings(self):
            raise ProviderError("instrument master download failed: offline")

    monkeypatch.setattr(cli, "_instrument_master", lambda ex: _Down())
    res = CliRunner().invoke(
        cli.app, ["sync-symbols", "--db", str(tmp_path / "x.db")],
        terminal_width=200,
    )
    assert res.exit_code == 1
    assert "download failed" in res.output
    assert not (tmp_path / "x.db").exists()  # nothing written


def test_csv_load_can_be_add_only(tmp_path) -> None:  # noqa: ANN001
    from papertrade_india import Exchange
    from papertrade_india.infrastructure.persistence import Persistence
    from papertrade_india.infrastructure.symbols import SymbolMaster

    csv_path = tmp_path / "sample.csv"
    csv_path.write_text("symbol,name,lot_size\nAAA,Sample A,1\nBBB,Sample B,1\n")
    persistence = Persistence(tmp_path / "s.db")
    master = SymbolMaster()
    with persistence.transaction() as conn:
        master.upsert(conn, "AAA", Exchange.NSE, name="OFFICIAL A", lot_size=250,
                      tick_size=0.1)
        master.delist(conn, "AAA", Exchange.NSE)

        assert master.load_csv(conn, csv_path, Exchange.NSE, overwrite=False) == 1

        kept = master.get(conn, "AAA", Exchange.NSE)
        assert (kept.name, kept.lot_size, kept.tick_size) == ("OFFICIAL A", 250, 0.1)
        assert kept.delisted_at is not None
        assert master.get(conn, "BBB", Exchange.NSE).name == "Sample B"

        # The default still replaces existing rows.
        assert master.load_csv(conn, csv_path, Exchange.NSE) == 2
        assert master.get(conn, "AAA", Exchange.NSE).name == "Sample A"


def test_second_quickstart_keeps_synced_symbol_data(tmp_path) -> None:  # noqa: ANN001
    from papertrade_india import Exchange, quickstart

    db = tmp_path / "q.db"
    broker = quickstart(db_path=db)
    with broker.persistence.transaction() as conn:
        broker.symbol_master.upsert(
            conn, "RELIANCE", Exchange.NSE, name="RELIANCE INDUSTRIES LTD",
            isin="INE002A01018", lot_size=1, tick_size=0.1,
        )

    again = quickstart(db_path=db)

    with again.persistence.read() as conn:
        row = again.symbol_master.get(conn, "RELIANCE", Exchange.NSE)
    assert row.name == "RELIANCE INDUSTRIES LTD"
    assert row.isin == "INE002A01018"
    assert row.tick_size == 0.1
