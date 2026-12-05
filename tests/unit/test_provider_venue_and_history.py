"""Provider-level regressions for Upstox venue matching and Yahoo history end dates.

Hermetic: Upstox's ``urlopen`` and the ``yfinance`` module are stubbed.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime, timedelta

import pytest

from papertrade_india.providers import ProviderError, UpstoxProvider, YFinanceProvider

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


# ── Yahoo failures must not look like "no data" ──────────────────
#
# The fakes below mirror how the installed yfinance behaves: by default
# ``history`` hides a network failure and returns an empty frame, while
# ``raise_errors=True`` makes that one call raise. Missing data raises the
# library's "ticker missing" exceptions under the flag; a date-range request
# on a symbol whose timezone lookup failed raises the timezone variant,
# whatever the cause. Rate limits always raise.


class _YFTickerMissingError(Exception):
    pass


class _YFTzMissingError(_YFTickerMissingError):
    pass


class _YFPricesMissingError(_YFTickerMissingError):
    """Same constructor and attributes as the library's class."""

    def __init__(self, ticker, debug_info, yahoo_reason=None):  # noqa: ANN001
        self.debug_info = debug_info
        self.yahoo_reason = yahoo_reason
        super().__init__(f"${ticker}: {yahoo_reason or 'no price data found ' + debug_info}")


class _YFRateLimitError(Exception):
    pass


_ROW = {"Open": 10.0, "High": 12.0, "Low": 9.0, "Close": 11.0, "Volume": 100}


class _FakeFrame(_FakeHistory):
    """Adds the column access the quote path uses (``frame["Close"].iloc[-1]``)."""

    def __init__(self, rows: list[tuple[datetime, dict]]) -> None:
        super().__init__(rows)
        self.columns = list(rows[0][1]) if rows else []

    def __getitem__(self, col: str) -> types.SimpleNamespace:
        return types.SimpleNamespace(iloc=[r[col] for _, r in self._rows])


def _install_yahoo(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    *,
    flag: bool = True,
    exceptions: bool = True,
) -> list[dict]:
    """Install a fake ``yfinance``.

    ``mode``: ``"down"`` (network failure), ``"rate"`` (rate limited),
    ``"unknown"`` (Yahoo has no such symbol), ``"tz-flake"`` (timezone
    lookup failed but the symbol exists), ``"ok"``, or
    ``"status-<code>"`` (Yahoo answered an error status whose JSON body
    the library reports as "prices missing" with the status in
    ``debug_info``), ``"chart-error"`` (a ``chart.error`` body: only its
    description survives, as ``yahoo_reason``), ``"no-chart"`` (a body
    without ``chart``: nothing about it survives).
    ``flag``: whether ``history`` accepts ``raise_errors``.
    ``exceptions``: whether ``yfinance.exceptions`` can be imported.
    """
    calls: list[dict] = []

    def _history(self, period=None, start=None, end=None, interval="1d",  # noqa: ANN001, ANN202
                 auto_adjust=True, raise_errors=False):
        calls.append({"period": period, "start": start, "raise_errors": raise_errors})
        if mode == "rate":
            raise _YFRateLimitError("Too Many Requests")
        if mode == "ok":
            return _FakeFrame([(datetime(2026, 5, 18), _ROW)])
        if not raise_errors:
            return _FakeFrame([])  # the library's default: errors hidden
        ranged = start is not None
        if mode == "down":
            if ranged:
                raise _YFTzMissingError("no timezone found")
            raise ConnectionError("simulated network failure")
        if mode == "unknown":
            if ranged:
                raise _YFTzMissingError("no timezone found")
            raise _YFPricesMissingError(
                self.sym, " (period=1d)",
                yahoo_reason="No data found, symbol may be delisted",
            )
        if mode.startswith("status-"):
            # In this fake a range request fails its timezone lookup
            # first; the one-day probe then reports the status.
            if ranged:
                raise _YFTzMissingError("no timezone found")
            code = mode.split("-", 1)[1]
            raise _YFPricesMissingError(
                self.sym, f" (period=1d)(Yahoo status_code = {code})",
            )
        if mode == "chart-error":
            raise _YFPricesMissingError(
                self.sym, " (1d 2026-05-18 -> 2026-05-19)",
                yahoo_reason="Internal error while fetching the chart",
            )
        if mode == "no-chart":
            raise _YFPricesMissingError(self.sym, " (1d 2026-05-18 -> 2026-05-19)")
        if mode == "tz-flake":
            if ranged:
                raise _YFTzMissingError("no timezone found")
            return _FakeFrame([(datetime(2026, 5, 18), _ROW)])
        raise AssertionError(mode)

    if flag:
        history = _history
    else:
        def history(self, period=None, start=None, end=None, interval="1d",  # noqa: ANN001, ANN202
                    auto_adjust=True):
            return _history(self, period, start, end, interval, auto_adjust)

    class _Ticker:
        def __init__(self, sym: str) -> None:
            self.sym = sym

        @property
        def fast_info(self):  # noqa: ANN201
            raise AttributeError("fast_info unavailable")

    _Ticker.history = history  # type: ignore[attr-defined]

    mod = types.ModuleType("yfinance")
    mod.Ticker = _Ticker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", mod)
    if exceptions:
        exc = types.ModuleType("yfinance.exceptions")
        exc.YFTickerMissingError = _YFTickerMissingError  # type: ignore[attr-defined]
        exc.YFTzMissingError = _YFTzMissingError  # type: ignore[attr-defined]
        exc.YFPricesMissingError = _YFPricesMissingError  # type: ignore[attr-defined]
        exc.YFRateLimitError = _YFRateLimitError  # type: ignore[attr-defined]
        mod.exceptions = exc  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "yfinance.exceptions", exc)
    else:
        monkeypatch.delitem(sys.modules, "yfinance.exceptions", raising=False)
    return calls


_DAY = date(2026, 5, 18)


def _breaker():  # noqa: ANN202
    from papertrade_india.providers import CircuitBreakerProvider

    return CircuitBreakerProvider(YFinanceProvider(), failure_threshold=5)


@pytest.mark.parametrize("mode", ["down", "rate"])
def test_yfinance_history_outage_raises(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    _install_yahoo(monkeypatch, mode)
    with pytest.raises(ProviderError):
        YFinanceProvider().get_history("X", _DAY, _DAY)
    breaker = _breaker()
    with pytest.raises(ProviderError):
        breaker.get_history("X", _DAY, _DAY)
    assert breaker.health.total_failures == 1


@pytest.mark.parametrize("mode", ["down", "rate"])
def test_yfinance_quote_outage_raises(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    _install_yahoo(monkeypatch, mode)
    with pytest.raises(ProviderError):
        YFinanceProvider().get_quote("X")
    breaker = _breaker()
    with pytest.raises(ProviderError):
        breaker.get_quote("X")
    assert breaker.health.total_failures == 1


def test_yfinance_unknown_symbol_is_empty_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_yahoo(monkeypatch, "unknown")
    assert YFinanceProvider().get_history("NOSUCH", _DAY, _DAY) == []
    assert YFinanceProvider().get_quote("NOSUCH") is None
    breaker = _breaker()
    assert breaker.get_history("NOSUCH", _DAY, _DAY) == []
    assert breaker.get_quote("NOSUCH") is None
    assert breaker.health.total_failures == 0
    assert breaker.health.total_calls == 2


def test_yfinance_timezone_lookup_failure_on_known_symbol_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The range call says "no timezone", but a plain one-day request shows
    # Yahoo knows the symbol: the range request failed, it is not empty.
    calls = _install_yahoo(monkeypatch, "tz-flake")
    with pytest.raises(ProviderError, match="timezone"):
        YFinanceProvider().get_history("X", _DAY, _DAY)
    assert [c["period"] for c in calls] == [None, "1d"]
    assert all(c["raise_errors"] for c in calls)


def test_yfinance_success_still_parses_with_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install_yahoo(monkeypatch, "ok")
    bars = YFinanceProvider().get_history("X", _DAY, _DAY)
    assert [b.close for b in bars] == [11.0]
    q = YFinanceProvider().get_quote("X")
    assert q is not None
    assert q.last == 11.0
    assert all(c["raise_errors"] for c in calls)


@pytest.mark.parametrize(
    ("flag", "exceptions"),
    [(False, True), (True, False), (False, False)],
    ids=["no-raise-errors-arg", "no-exceptions-module", "neither"],
)
def test_yfinance_without_mechanism_keeps_old_behaviour(
    monkeypatch: pytest.MonkeyPatch, flag: bool, exceptions: bool,
) -> None:
    # A yfinance without the per-call switch (or without the exception
    # classes needed to read it) falls back to today's behaviour: an
    # outage still looks empty, and nothing crashes.
    calls = _install_yahoo(monkeypatch, "down", flag=flag, exceptions=exceptions)
    assert YFinanceProvider().get_history("X", _DAY, _DAY) == []
    assert YFinanceProvider().get_quote("X") is None
    assert not any(c["raise_errors"] for c in calls)


# ── An error status with a JSON body ─────────────────────────────
#
# yfinance reads the body of an error response and raises its "prices
# missing" exception. Only the ``status_code`` shape keeps the HTTP status,
# inside the exception's ``debug_info``; a 5xx, 429, 401 or 403 there is a
# failure, any other status stays "no data". A ``chart.error``
# body keeps just its description (the error code and HTTP status are
# dropped), and a body without ``chart`` raises exactly what an empty chart
# raises, so both stay "no data".


@pytest.mark.parametrize("code", ["500", "503", "429", "401", "403"])
def test_yfinance_error_status_body_raises(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    _install_yahoo(monkeypatch, f"status-{code}")
    with pytest.raises(ProviderError, match=f"status {code}"):
        YFinanceProvider().get_quote("X")
    # A range request reaches the status through the one-day probe.
    with pytest.raises(ProviderError, match=f"status {code}"):
        YFinanceProvider().get_history("X", _DAY, _DAY)
    breaker = _breaker()
    with pytest.raises(ProviderError):
        breaker.get_quote("X")
    assert breaker.health.total_failures == 1


@pytest.mark.parametrize("code", ["404", "400"])
def test_yfinance_other_status_body_is_empty(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    _install_yahoo(monkeypatch, f"status-{code}")
    assert YFinanceProvider().get_quote("NOSUCH") is None
    assert YFinanceProvider().get_history("NOSUCH", _DAY, _DAY) == []


@pytest.mark.parametrize("mode", ["chart-error", "no-chart"])
def test_yfinance_body_without_a_status_stays_empty(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    # Nothing in the exception says whether Yahoo failed, so the
    # conservative reading ("no data") is kept.
    _install_yahoo(monkeypatch, mode)
    assert YFinanceProvider().get_quote("X") is None
    assert YFinanceProvider().get_history("X", _DAY, _DAY) == []
