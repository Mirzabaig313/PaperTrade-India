"""Hermetic tests for the Upstox instrument-master resolver.

Inject a records list so there's no network/cache I/O.
"""

from __future__ import annotations

import gzip

import pytest

from papertrade_india.providers import (
    ProviderError,
    UpstoxInstrumentMaster,
    UpstoxProvider,
)

_RECORDS = [
    {"segment": "NSE_EQ", "instrument_type": "EQ",
     "trading_symbol": "RELIANCE", "instrument_key": "NSE_EQ|INE002A01018"},
    {"segment": "NSE_EQ", "instrument_type": "EQ",
     "trading_symbol": "TCS", "instrument_key": "NSE_EQ|INE467B01029"},
    # Non-equity / other-segment rows must be ignored.
    {"segment": "NSE_FO", "instrument_type": "FUT",
     "trading_symbol": "RELIANCE", "instrument_key": "NSE_FO|12345"},
    {"segment": "NSE_INDEX", "instrument_type": "INDEX",
     "trading_symbol": "NIFTY 50", "instrument_key": "NSE_INDEX|Nifty 50"},
]


def test_resolves_equity_symbol() -> None:
    m = UpstoxInstrumentMaster(records=_RECORDS)
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    assert m.resolve("TCS") == "NSE_EQ|INE467B01029"


def test_case_insensitive() -> None:
    m = UpstoxInstrumentMaster(records=_RECORDS)
    assert m.resolve("reliance") == "NSE_EQ|INE002A01018"


def test_unknown_symbol_returns_none() -> None:
    m = UpstoxInstrumentMaster(records=_RECORDS)
    assert m.resolve("NOSUCH") is None


def test_only_indexes_nse_equity() -> None:
    m = UpstoxInstrumentMaster(records=_RECORDS)
    # The FO RELIANCE row must not clobber the equity one.
    assert m.resolve("RELIANCE").startswith("NSE_EQ|")
    # Non-equity segment isn't resolvable.
    assert m.resolve("NIFTY 50") is None
    assert m.resolve("RELIANCE", segment="NSE_FO") is None


def test_symbols_listing() -> None:
    m = UpstoxInstrumentMaster(records=_RECORDS)
    assert m.symbols() == ["RELIANCE", "TCS"]


def test_wires_into_upstox_provider_resolver() -> None:
    # The master's resolve() must satisfy UpstoxProvider's resolve hook
    # signature (symbol, segment) -> key | None.
    m = UpstoxInstrumentMaster(records=_RECORDS)
    p = UpstoxProvider(access_token="X", resolve=m.resolve)
    # We don't hit the network here; just confirm resolution wiring by
    # checking the private resolver path returns the expected key.
    assert p._instrument_key("RELIANCE") == "NSE_EQ|INE002A01018"
    assert p._instrument_key("NOSUCH") is None


def test_corrupt_cache_triggers_redownload(tmp_path, monkeypatch) -> None:
    import gzip
    import json as _json

    cache = tmp_path / "instr.json.gz"
    cache.write_bytes(b"not a valid gzip file")  # simulate truncated cache

    m = UpstoxInstrumentMaster(cache_path=cache)
    good = gzip.compress(_json.dumps(_RECORDS).encode())
    monkeypatch.setattr(m, "_download", lambda: good)

    # Corrupt cache must be discarded and re-downloaded, not wedge resolve.
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    # And the cache is now repaired (valid gz written atomically).
    assert cache.read_bytes() == good


def _gz(records: list[dict]) -> bytes:
    import gzip
    import json as _json

    return gzip.compress(_json.dumps(records).encode())


_NEWCO = {"segment": "NSE_EQ", "instrument_type": "EQ",
          "trading_symbol": "NEWCO", "instrument_key": "NSE_EQ|INE000N01011"}
_NEWER = {"segment": "NSE_EQ", "instrument_type": "EQ",
          "trading_symbol": "NEWER", "instrument_key": "NSE_EQ|INE000N01022"}


class _Clock:
    """Injectable wall clock. Seeded from real time so the on-disk cache
    file's mtime (real time) compares sensibly against it."""

    def __init__(self) -> None:
        import time

        self.now = time.time()

    def __call__(self) -> float:
        return self.now


class _Downloads:
    """Scripted ``_download``: each call pops the next outcome."""

    def __init__(self, *outcomes: object) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def __call__(self) -> bytes:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]


def test_long_running_resolver_refreshes_after_ttl(tmp_path, monkeypatch) -> None:
    # Regression: the in-memory index was built once and kept
    # forever, so a long-running process never saw new listings.
    clock = _Clock()
    m = UpstoxInstrumentMaster(
        cache_path=tmp_path / "instr.json.gz", ttl_seconds=100, clock=clock,
    )
    downloads = _Downloads(_gz(_RECORDS), _gz([*_RECORDS, _NEWCO]))
    monkeypatch.setattr(m, "_download", downloads)

    assert m.resolve("NEWCO") is None  # not listed yet
    clock.now += 50
    assert m.resolve("NEWCO") is None  # still within TTL: no refetch
    assert downloads.calls == 1

    clock.now += 51  # past the TTL
    assert m.resolve("NEWCO") == "NSE_EQ|INE000N01011"
    assert downloads.calls == 2


def test_failed_refresh_keeps_last_good_index_and_backs_off(
    tmp_path, monkeypatch,
) -> None:
    from papertrade_india.providers import upstox_instruments as ui

    clock = _Clock()
    m = UpstoxInstrumentMaster(
        cache_path=tmp_path / "instr.json.gz", ttl_seconds=100, clock=clock,
    )
    downloads = _Downloads(
        _gz([*_RECORDS, _NEWCO]),
        ProviderError("instrument master download failed: timed out"),
        _gz([*_RECORDS, _NEWCO, _NEWER]),
    )
    monkeypatch.setattr(m, "_download", downloads)
    assert m.resolve("NEWCO") == "NSE_EQ|INE000N01011"

    clock.now += 101  # expired; the refresh fails
    assert m.resolve("NEWCO") == "NSE_EQ|INE000N01011"  # last good index
    assert downloads.calls == 2
    # Backing off: an immediate retry must not re-download on every call.
    assert m.resolve("NEWCO") == "NSE_EQ|INE000N01011"
    assert downloads.calls == 2

    clock.now += ui._REFRESH_RETRY_SECONDS + 1
    assert m.resolve("NEWER") == "NSE_EQ|INE000N01022"
    assert downloads.calls == 3


def test_refresh_to_empty_index_keeps_last_good(tmp_path, monkeypatch) -> None:
    clock = _Clock()
    m = UpstoxInstrumentMaster(
        cache_path=tmp_path / "instr.json.gz", ttl_seconds=100, clock=clock,
    )
    monkeypatch.setattr(m, "_download", _Downloads(_gz(_RECORDS), _gz([])))
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    clock.now += 101
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"


@pytest.mark.parametrize(
    "bad",
    [
        _gz([]),  # an empty master
        _gz([{"segment": "NSE_FO", "trading_symbol": "X", "instrument_key": "K"}]),
        b"not gzip at all",  # unparseable
        _gz({"error": "maintenance"}),  # JSON, but not a list of records
    ],
    ids=["empty", "no-equities", "not-gzip", "not-a-list"],
)
def test_bad_refresh_leaves_disk_cache_untouched(tmp_path, monkeypatch, bad) -> None:
    # Regression: the refresh wrote the download to disk before checking
    # it, so a later process re-read the fresh-looking bad file until the
    # disk TTL ran out.
    import os

    cache = tmp_path / "instr.json.gz"
    clock = _Clock()
    m = UpstoxInstrumentMaster(cache_path=cache, ttl_seconds=100, clock=clock)
    downloads = _Downloads(_gz(_RECORDS), bad, _gz([*_RECORDS, _NEWCO]))
    monkeypatch.setattr(m, "_download", downloads)
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    good_bytes = cache.read_bytes()
    # Age the file past the disk TTL so the refresh downloads.
    os.utime(cache, (clock.now - 200, clock.now - 200))
    clock.now += 101

    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"  # last good index
    assert downloads.calls == 2
    assert cache.read_bytes() == good_bytes  # bad download not written

    # After the back-off the retry downloads again and picks up the good file.
    from papertrade_india.providers import upstox_instruments as ui

    clock.now += ui._REFRESH_RETRY_SECONDS + 1
    assert m.resolve("NEWCO") == "NSE_EQ|INE000N01011"
    assert downloads.calls == 3
    assert cache.read_bytes() == _gz([*_RECORDS, _NEWCO])


@pytest.mark.parametrize(
    "bad", [_gz([]), _gz({"error": "maintenance"})], ids=["empty", "not-a-list"],
)
def test_fresh_but_unusable_cache_file_is_replaced(tmp_path, monkeypatch, bad) -> None:
    # A cache file left by an older version (written before validation)
    # is fresh by mtime but useless; it is re-downloaded, not trusted.
    cache = tmp_path / "instr.json.gz"
    cache.write_bytes(bad)
    m = UpstoxInstrumentMaster(cache_path=cache, ttl_seconds=100, clock=_Clock())
    downloads = _Downloads(_gz(_RECORDS))
    monkeypatch.setattr(m, "_download", downloads)
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    assert downloads.calls == 1
    assert cache.read_bytes() == _gz(_RECORDS)


@pytest.mark.parametrize(
    "bad",
    [
        _gz([]),
        b"not gzip at all",
        _gz({"error": "maintenance"}),
        gzip.compress(b"[\"\xff\"]"),  # JSON bytes that are not UTF-8
    ],
    ids=["empty", "not-gzip", "not-a-list", "not-utf8"],
)
def test_bad_first_download_raises_and_writes_no_cache(
    tmp_path, monkeypatch, bad,
) -> None:
    cache = tmp_path / "instr.json.gz"
    m = UpstoxInstrumentMaster(cache_path=cache, clock=_Clock())
    monkeypatch.setattr(m, "_download", _Downloads(bad))
    with pytest.raises(ProviderError):
        m.resolve("RELIANCE")
    assert not cache.exists()
    assert list(tmp_path.iterdir()) == []  # no temp file left behind either


def test_first_load_failure_still_raises(tmp_path, monkeypatch) -> None:
    m = UpstoxInstrumentMaster(cache_path=tmp_path / "instr.json.gz", clock=_Clock())
    monkeypatch.setattr(
        m, "_download", _Downloads(ProviderError("instrument master download failed")),
    )
    with pytest.raises(ProviderError, match="download failed"):
        m.resolve("RELIANCE")


def test_injected_records_never_expire(monkeypatch) -> None:
    clock = _Clock()
    m = UpstoxInstrumentMaster(records=_RECORDS, ttl_seconds=1, clock=clock)

    def _no_io() -> bytes:
        raise AssertionError("injected records must not trigger I/O")

    monkeypatch.setattr(m, "_download", _no_io)
    clock.now += 10_000
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"


def test_resolver_outage_propagates_as_provider_error() -> None:
    # A resolver that raises ProviderError (e.g. download failed) must
    # propagate through UpstoxProvider — NOT be swallowed as "unknown".
    def _boom(_sym, _seg):
        raise ProviderError("instrument master download failed")

    p = UpstoxProvider(access_token="X", resolve=_boom)
    with pytest.raises(ProviderError, match="download failed"):
        p._instrument_key("RELIANCE")


# ── Listing metadata (lot, tick, ISIN) and BSE ───────────────────────

# Shapes copied from the real Upstox exchange files: ``tick_size`` is in
# paise, ``instrument_type`` is the NSE series or the BSE group.
_NSE_LISTINGS = [
    {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "EQ",
     "trading_symbol": "RELIANCE", "name": "RELIANCE INDUSTRIES LTD",
     "isin": "INE002A01018", "instrument_key": "NSE_EQ|INE002A01018",
     "lot_size": 1, "tick_size": 10.0},
    # SME series: trades in fixed lots.
    {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "SM",
     "trading_symbol": "KCK", "name": "KCK INDUSTRIES LTD",
     "isin": "INE0J1E01027", "instrument_key": "NSE_EQ|INE0J1E01027",
     "lot_size": 2500, "tick_size": 5.0},
    # A debt line sharing an equity's symbol must never be read as it.
    {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "D1",
     "trading_symbol": "RELIANCE", "name": "RELIANCE NCD",
     "isin": "INE002A08PJ0", "instrument_key": "NSE_EQ|INE002A08PJ0",
     "lot_size": 7, "tick_size": 1.0},
    {"segment": "NSE_FO", "exchange": "NSE", "instrument_type": "FUT",
     "trading_symbol": "RELIANCE", "instrument_key": "NSE_FO|1",
     "lot_size": 500, "tick_size": 10.0},
]

_BSE_LISTINGS = [
    {"segment": "BSE_EQ", "exchange": "BSE", "instrument_type": "A",
     "trading_symbol": "RELIANCE", "name": "RELIANCE INDUSTRIES LTD.",
     "isin": "INE002A01018", "instrument_key": "BSE_EQ|INE002A01018",
     "lot_size": 1, "tick_size": 5.0},
    # BSE SME group.
    {"segment": "BSE_EQ", "exchange": "BSE", "instrument_type": "M",
     "trading_symbol": "EKENNIS", "name": "Ekennis Software Service Limit",
     "isin": "INE0KCM01010", "instrument_key": "BSE_EQ|INE0KCM01010",
     "lot_size": 800, "tick_size": 1.0},
    # Government security: not a share.
    {"segment": "BSE_EQ", "exchange": "BSE", "instrument_type": "G",
     "trading_symbol": "742KL34", "name": "742KERSDL34",
     "isin": "IN2020240001", "instrument_key": "BSE_EQ|IN2020240001",
     "lot_size": 1, "tick_size": 1.0},
]


def test_nse_listings_carry_lot_tick_isin_in_rupees() -> None:
    m = UpstoxInstrumentMaster(records=_NSE_LISTINGS)
    by_sym = {r.symbol: r for r in m.listings()}
    assert set(by_sym) == {"RELIANCE", "KCK"}  # debt and F&O rows skipped
    kck = by_sym["KCK"]
    assert kck.lot_size == 2500
    assert kck.tick_size == pytest.approx(0.05)  # 5 paise
    assert kck.isin == "INE0J1E01027"
    assert kck.name == "KCK INDUSTRIES LTD"
    assert by_sym["RELIANCE"].tick_size == pytest.approx(0.10)
    assert by_sym["RELIANCE"].lot_size == 1


def test_nse_resolve_index_still_holds_eq_series_only() -> None:
    # Widening the price resolver to SME series is a separate decision;
    # the listing metadata covers them without changing what is priced.
    m = UpstoxInstrumentMaster(records=_NSE_LISTINGS)
    assert m.symbols() == ["RELIANCE"]


def test_bse_master_defaults_to_the_bse_file_and_cache() -> None:
    from papertrade_india.providers import upstox_instruments as ui

    m = UpstoxInstrumentMaster(exchange="BSE")
    assert m._url.endswith("/BSE.json.gz")
    assert m._cache_path.name == "upstox_bse_instruments.json.gz"
    assert UpstoxInstrumentMaster()._url == ui._NSE_URL


def test_bse_master_resolves_and_lists_bse_equities() -> None:
    m = UpstoxInstrumentMaster(records=[*_NSE_LISTINGS, *_BSE_LISTINGS],
                               exchange="BSE")
    assert m.resolve("RELIANCE") == "BSE_EQ|INE002A01018"
    assert m.resolve("RELIANCE", segment="BSE_EQ") == "BSE_EQ|INE002A01018"
    assert m.resolve("RELIANCE", segment="NSE_EQ") is None
    assert m.resolve("742KL34") is None
    by_sym = {r.symbol: r for r in m.listings()}
    assert set(by_sym) == {"RELIANCE", "EKENNIS"}
    assert by_sym["EKENNIS"].lot_size == 800
    assert by_sym["EKENNIS"].tick_size == pytest.approx(0.01)


def test_bse_master_wires_into_a_bse_upstox_provider() -> None:
    m = UpstoxInstrumentMaster(records=_BSE_LISTINGS, exchange="BSE")
    p = UpstoxProvider(access_token="X", exchange="BSE", resolve=m.resolve)
    assert p._instrument_key("RELIANCE") == "BSE_EQ|INE002A01018"


def test_nse_master_ignores_bse_rows() -> None:
    m = UpstoxInstrumentMaster(records=[*_NSE_LISTINGS, *_BSE_LISTINGS])
    assert m.resolve("RELIANCE") == "NSE_EQ|INE002A01018"
    assert "EKENNIS" not in {r.symbol for r in m.listings()}


def test_bse_download_without_bse_equities_is_not_cached(
    tmp_path, monkeypatch,
) -> None:
    cache = tmp_path / "bse.json.gz"
    m = UpstoxInstrumentMaster(cache_path=cache, exchange="BSE", clock=_Clock())
    monkeypatch.setattr(m, "_download", _Downloads(_gz(_NSE_LISTINGS)))
    with pytest.raises(ProviderError):
        m.listings()
    assert not cache.exists()


def test_listing_with_missing_or_bad_lot_and_tick_reports_none() -> None:
    recs = [
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "NOLOT",
         "instrument_key": "NSE_EQ|X1"},
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "BADLOT",
         "instrument_key": "NSE_EQ|X2", "lot_size": 0, "tick_size": -1.0},
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "FRACLOT",
         "instrument_key": "NSE_EQ|X3", "lot_size": 2.5, "tick_size": "x"},
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "BOOLLOT",
         "instrument_key": "NSE_EQ|X4", "lot_size": True, "tick_size": None},
    ]
    m = UpstoxInstrumentMaster(records=recs)
    listed = m.listings()
    assert len(listed) == 4
    for r in listed:
        assert r.lot_size is None
        assert r.tick_size is None
        assert r.isin is None


def test_unknown_exchange_is_refused() -> None:
    with pytest.raises(ValueError, match="NSE or BSE"):
        UpstoxInstrumentMaster(exchange="MCX")
