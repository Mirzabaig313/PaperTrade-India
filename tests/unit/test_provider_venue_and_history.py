"""Provider-level regressions for Upstox venue matching and Yahoo history end dates.

Hermetic: Upstox's ``urlopen`` and the ``yfinance`` module are stubbed.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime, timedelta

import pytest

from papertrade_india.providers import UpstoxProvider, YFinanceProvider

_URLOPEN = "papertrade_india.providers.upstox.urllib.request.urlopen"


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read(self, *_a: object) -> bytes:
        return self._body


def _serve(monkeypatch: pytest.MonkeyPatch, data: dict) -> None:
    body = json.dumps({"status": "success", "data": data})
    monkeypatch.setattr(_URLOPEN, lambda *_a, **_kw: _FakeResponse(body))


def _bse_upstox() -> UpstoxProvider:
    return UpstoxProvider(
        access_token="T",
        exchange="BSE",
        instrument_key_map={"X": "BSE_EQ|INE000X01011"},
    )


# ── Upstox must not accept another venue's block ─────────────────


def test_upstox_bse_request_rejects_nse_block(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"NSE_EQ:X": {"last_price": 100.0}})
    assert _bse_upstox().get_quote("X") is None


def test_upstox_bse_request_picks_bse_block(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        {"NSE_EQ:X": {"last_price": 100.0}, "BSE_EQ:X": {"last_price": 120.0}},
    )
    q = _bse_upstox().get_quote("X")
    assert q is not None
    assert q.last == 120.0


def test_upstox_nse_request_still_matches_nse_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, {"NSE_EQ:X": {"last_price": 100.0}})
    p = UpstoxProvider(access_token="T", instrument_key_map={"X": "NSE_EQ|INE000X01011"})
    q = p.get_quote("X")
    assert q is not None
    assert q.last == 100.0


def test_upstox_bse_provider_refuses_nse_instrument_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Misconfigured map: an NSE key on a BSE provider must not be queried.
    _serve(monkeypatch, {"NSE_EQ|INE000X01011": {"last_price": 100.0}})
    p = UpstoxProvider(
        access_token="T", exchange="BSE",
        instrument_key_map={"X": "NSE_EQ|INE000X01011"},
    )
    assert p.get_quote("X") is None


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
def test_upstox_non_finite_last_price_is_unknown(
    monkeypatch: pytest.MonkeyPatch, bad: str,
) -> None:
    body = f'{{"status": "success", "data": {{"BSE_EQ:X": {{"last_price": {bad}}}}}}}'
    monkeypatch.setattr(_URLOPEN, lambda *_a, **_kw: _FakeResponse(body))
    assert _bse_upstox().get_quote("X") is None


# ── Yahoo history end date is inclusive ──────────────────────────


class _FakeHistory:
    """Minimal DataFrame stand-in: ``empty`` + ``iterrows``."""

    def __init__(self, rows: list[tuple[datetime, dict]]) -> None:
        self._rows = rows
        self.empty = not rows

    def iterrows(self):  # noqa: ANN201
        return iter(self._rows)


@pytest.fixture
def fake_yfinance(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """``Ticker.history`` treats ``end`` as exclusive, like the real API."""
    calls: list[dict] = []
    day = date(2026, 5, 18)
    row = {"Open": 10.0, "High": 12.0, "Low": 9.0, "Close": 11.0, "Volume": 100}

    class _Ticker:
        def __init__(self, sym: str) -> None:
            self.sym = sym

        def history(self, start=None, end=None, **kw):  # noqa: ANN001, ANN201
            calls.append({"sym": self.sym, "start": start, "end": end, **kw})
            s, e = date.fromisoformat(start), date.fromisoformat(end)
            rows = [(datetime(day.year, day.month, day.day), row)] if s <= day < e else []
            return _FakeHistory(rows)

    mod = types.ModuleType("yfinance")
    mod.Ticker = _Ticker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", mod)
    return calls


def test_yfinance_one_day_inclusive_history(fake_yfinance: list[dict]) -> None:
    day = date(2026, 5, 18)
    bars = YFinanceProvider().get_history("X", day, day)
    assert len(bars) == 1
    assert bars[0].timestamp.date() == day
    assert bars[0].close == 11.0
    assert fake_yfinance[0]["end"] == str(day + timedelta(days=1))


def test_yfinance_history_uses_venue_suffix(fake_yfinance: list[dict]) -> None:
    day = date(2026, 5, 18)
    YFinanceProvider("BO").get_history("X", day, day)
    assert fake_yfinance[0]["sym"] == "X.BO"
