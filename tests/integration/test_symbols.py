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
