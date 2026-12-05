"""Unit tests for REST/HTTP-based providers, with the network stubbed.

These providers all use ``urllib.request.urlopen`` against fixed hosts.
The tests monkey-patch that one entry point so we can exercise the full
parse path without touching the network.
"""

from __future__ import annotations

import http.client
import json
from datetime import datetime
from typing import Any

import pytest

from papertrade_india.providers import (
    NSEBhavcopyProvider,
    ProviderError,
    StooqProvider,
)
from papertrade_india.providers.alphavantage import AlphaVantageProvider
from papertrade_india.providers.finnhub import FinnhubProvider
from papertrade_india.providers.twelvedata import TwelveDataProvider


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read(self) -> bytes:
        return self._body


@pytest.fixture()
def fake_urlopen(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """Patch every provider's ``urllib.request.urlopen`` import to return a fake."""
    captured: dict[str, str] = {}

    def make(body: str):
        def _opener(req_or_url: Any, timeout: float = 0) -> _FakeResponse:
            url = req_or_url.full_url if hasattr(req_or_url, "full_url") else req_or_url
            captured["last_url"] = url
            return _FakeResponse(body)
        return _opener

    yield make, captured


# ── Stooq ────────────────────────────────────────────────────────────


def test_stooq_parses_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    body = (
        "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
        "RELIANCE.IN,2026-05-22,18:00:00,2900.50,2950.00,2880.00,2940.75,1234567\n"
    )
    monkeypatch.setattr(
        "papertrade_india.providers.stooq.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = StooqProvider()
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.75
    assert q.high == 2950.0
    assert q.low == 2880.0
    assert q.volume == 1234567
    assert q.source == "stooq"


def test_stooq_returns_none_on_unknown_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = (
        "Symbol,Date,Time,Open,High,Low,Close,Volume\n"
        "UNKNOWN.IN,N/D,N/D,N/D,N/D,N/D,N/D,N/D\n"
    )
    monkeypatch.setattr(
        "papertrade_india.providers.stooq.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = StooqProvider()
    assert p.get_quote("UNKNOWN") is None


def test_stooq_raises_on_network_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.error import URLError

    def _raise(*_a: object, **_kw: object) -> None:
        raise URLError("boom")

    monkeypatch.setattr(
        "papertrade_india.providers.stooq.urllib.request.urlopen", _raise,
    )
    p = StooqProvider()
    with pytest.raises(ProviderError):
        p.get_quote("RELIANCE")


def _stooq_body(monkeypatch: pytest.MonkeyPatch, body: str) -> StooqProvider:
    monkeypatch.setattr(
        "papertrade_india.providers.stooq.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    return StooqProvider()


@pytest.mark.parametrize(
    "body",
    [
        "<html><body>Service temporarily unavailable</body></html>\n",
        "Exceeded the daily hits limit\n",
        "",
    ],
    ids=["html", "limit-text", "empty"],
)
def test_stooq_quote_non_csv_body_raises(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    # A 200 that isn't the quote CSV is a failed call, not an unknown symbol.
    p = _stooq_body(monkeypatch, body)
    with pytest.raises(ProviderError, match="unexpected"):
        p.get_quote("RELIANCE")


_STOOQ_HISTORY = (
    "Date,Open,High,Low,Close,Volume\n"
    "2026-05-21,2900,2950,2880,2940,1000\n"
    "2026-05-22,2940,2960,2930,2950,2000\n"
)


def test_stooq_history_parses_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    p = _stooq_body(monkeypatch, _STOOQ_HISTORY)
    bars = p.get_history("RELIANCE", date(2026, 5, 21), date(2026, 5, 22))
    assert [b.close for b in bars] == [2940.0, 2950.0]


def test_stooq_history_no_data_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    p = _stooq_body(monkeypatch, "No data")
    assert p.get_history("NOSUCH", date(2026, 5, 21), date(2026, 5, 22)) == []


def test_stooq_history_non_csv_body_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    p = _stooq_body(monkeypatch, "<html><body>blocked</body></html>")
    with pytest.raises(ProviderError, match="unexpected"):
        p.get_history("RELIANCE", date(2026, 5, 21), date(2026, 5, 22))


# ── Malformed JSON shapes raise instead of reading as "unknown" ──────


def _patch_body(monkeypatch: pytest.MonkeyPatch, module: str, body: str) -> None:
    monkeypatch.setattr(
        f"papertrade_india.providers.{module}.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )


@pytest.mark.parametrize("body", ["null", "[]", '"maintenance"'])
def test_finnhub_non_object_json_raises(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    _patch_body(monkeypatch, "finnhub", body)
    with pytest.raises(ProviderError, match="unexpected"):
        FinnhubProvider(api_key="X").get_quote("RELIANCE")


@pytest.mark.parametrize("body", ["null", "[]"])
def test_alphavantage_non_object_json_raises(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    _patch_body(monkeypatch, "alphavantage", body)
    with pytest.raises(ProviderError, match="unexpected"):
        AlphaVantageProvider(api_key="X").get_quote("RELIANCE")


def test_alphavantage_quote_without_expected_key_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_body(monkeypatch, "alphavantage", json.dumps({"something": "else"}))
    with pytest.raises(ProviderError, match="unexpected"):
        AlphaVantageProvider(api_key="X").get_quote("RELIANCE")


def test_alphavantage_history_without_expected_key_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    _patch_body(monkeypatch, "alphavantage", json.dumps({"Meta Data": {}}))
    with pytest.raises(ProviderError, match="unexpected"):
        AlphaVantageProvider(api_key="X").get_history(
            "RELIANCE", date(2026, 5, 21), date(2026, 5, 22),
        )


def test_alphavantage_empty_global_quote_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_body(monkeypatch, "alphavantage", json.dumps({"Global Quote": {}}))
    assert AlphaVantageProvider(api_key="X").get_quote("NOSUCH") is None


@pytest.mark.parametrize("body", ["null", "[]"])
def test_twelvedata_non_object_json_raises(
    monkeypatch: pytest.MonkeyPatch, body: str,
) -> None:
    _patch_body(monkeypatch, "twelvedata", body)
    with pytest.raises(ProviderError, match="unexpected"):
        TwelveDataProvider(api_key="X").get_quote("RELIANCE")


def test_twelvedata_history_without_values_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    _patch_body(monkeypatch, "twelvedata", json.dumps({"meta": {}, "status": "ok"}))
    with pytest.raises(ProviderError, match="unexpected"):
        TwelveDataProvider(api_key="X").get_history(
            "RELIANCE", date(2026, 5, 21), date(2026, 5, 22),
        )


def test_twelvedata_history_unknown_symbol_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    body = json.dumps({"status": "error", "code": 404, "message": "not found"})
    _patch_body(monkeypatch, "twelvedata", body)
    assert TwelveDataProvider(api_key="X").get_history(
        "NOSUCH", date(2026, 5, 21), date(2026, 5, 22),
    ) == []


_TD_EMPTY_RANGE = (
    "No data is available on the specified dates. "
    "Try setting different start/end dates."
)


@pytest.mark.parametrize("code", [400, "400"])
def test_twelvedata_history_empty_range_is_empty(
    monkeypatch: pytest.MonkeyPatch, code: object,
) -> None:
    # A valid symbol over dates with no bars comes back as an error payload
    # (code 400) whose message says so; that is "no data", not a failure.
    from datetime import date

    body = json.dumps({"status": "error", "code": code, "message": _TD_EMPTY_RANGE})
    _patch_body(monkeypatch, "twelvedata", body)
    assert TwelveDataProvider(api_key="X").get_history(
        "RELIANCE", date(2026, 5, 23), date(2026, 5, 24),
    ) == []


def test_twelvedata_empty_range_sent_as_http_400_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What the service actually answers for a valid symbol over a weekend
    # (checked live with the public demo key): HTTP 400 and this body.
    import io
    from datetime import date
    from urllib.error import HTTPError

    body = json.dumps({
        "code": 400,
        "message": _TD_EMPTY_RANGE,
        "status": "error",
        "meta": {"symbol": "AAPL", "interval": "1day", "exchange": ""},
    })

    def _open(*_a: object, **_kw: object) -> _FakeResponse:
        raise HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body.encode()))  # type: ignore[arg-type]

    monkeypatch.setattr(
        "papertrade_india.providers.twelvedata.urllib.request.urlopen", _open,
    )
    assert TwelveDataProvider(api_key="X").get_history(
        "RELIANCE", date(2026, 5, 23), date(2026, 5, 24),
    ) == []


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (401, "**apikey** parameter is incorrect or not specified."),
        (403, "No data is available on your current plan."),
        (429, "You have run out of API credits for the current minute."),
        (500, "No data is available right now, internal error."),
        (503, "Service unavailable."),
        (400, "**interval** parameter is missing or incorrect."),
        (None, "something unexpected"),
    ],
    ids=["auth", "plan-403", "rate-limit", "5xx-with-phrase", "503", "bad-param", "no-code"],
)
def test_twelvedata_failure_payloads_still_raise(
    monkeypatch: pytest.MonkeyPatch, code: object, message: str,
) -> None:
    # Auth, rate limits and server errors raise even when the message
    # happens to contain a "no data" phrase; an unrecognised 400 raises too.
    body = json.dumps({"status": "error", "code": code, "message": message})
    _patch_body(monkeypatch, "twelvedata", body)
    with pytest.raises(ProviderError):
        TwelveDataProvider(api_key="X").get_quote("RELIANCE")


def test_twelvedata_http_error_without_no_data_body_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from urllib.error import HTTPError

    def _open(*_a: object, **_kw: object) -> _FakeResponse:
        raise HTTPError("u", 400, "Bad Request", {}, io.BytesIO(b"<html>oops</html>"))  # type: ignore[arg-type]

    monkeypatch.setattr(
        "papertrade_india.providers.twelvedata.urllib.request.urlopen", _open,
    )
    with pytest.raises(ProviderError, match="HTTP 400"):
        TwelveDataProvider(api_key="X").get_quote("RELIANCE")


# ── Scraper libraries (stubbed) ──────────────────────────────────────


def _stub_module(monkeypatch: pytest.MonkeyPatch, name: str, **attrs: object) -> None:
    import sys
    import types

    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, name, mod)


def test_jugaad_non_dict_response_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from papertrade_india.providers.jugaad import JugaadDataProvider

    class _Live:
        def stock_quote(self, symbol: str) -> object:
            return "<html>Resource not found</html>"

    _stub_module(monkeypatch, "jugaad_data")
    _stub_module(monkeypatch, "jugaad_data.nse", NSELive=_Live)
    with pytest.raises(ProviderError, match="unexpected"):
        JugaadDataProvider().get_quote("RELIANCE")


def test_jugaad_dict_without_price_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from papertrade_india.providers.jugaad import JugaadDataProvider

    class _Live:
        def stock_quote(self, symbol: str) -> object:
            return {"info": {}}

    _stub_module(monkeypatch, "jugaad_data")
    _stub_module(monkeypatch, "jugaad_data.nse", NSELive=_Live)
    assert JugaadDataProvider().get_quote("NOSUCH") is None


def test_nsepython_non_dict_response_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from papertrade_india.providers.nsepython import NSEPythonProvider

    _stub_module(monkeypatch, "nsepython", nsefetch=lambda url: "<html>denied</html>")
    with pytest.raises(ProviderError, match="unexpected"):
        NSEPythonProvider().get_quote("RELIANCE")


# ── Alpha Vantage ─────────────────────────────────────────────────────


def test_alphavantage_requires_api_key() -> None:
    p = AlphaVantageProvider(api_key=None)
    with pytest.raises(ProviderError, match="API key"):
        p.get_quote("RELIANCE")


def test_alphavantage_parses_global_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps(
        {
            "Global Quote": {
                "01. symbol": "RELIANCE.BSE",
                "02. open": "2900.0",
                "03. high": "2950.0",
                "04. low": "2880.0",
                "05. price": "2940.0",
                "06. volume": "12345",
                "08. previous close": "2920.0",
            },
        },
    )
    monkeypatch.setattr(
        "papertrade_india.providers.alphavantage.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = AlphaVantageProvider(api_key="X")
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0
    assert q.prev_close == 2920.0
    assert q.volume == 12345


def test_alphavantage_rate_limit_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"Note": "API call frequency limit"})
    monkeypatch.setattr(
        "papertrade_india.providers.alphavantage.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = AlphaVantageProvider(api_key="X")
    with pytest.raises(ProviderError, match="rate-limit"):
        p.get_quote("RELIANCE")


# ── Twelve Data ───────────────────────────────────────────────────────


def test_twelvedata_parses_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps(
        {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "datetime": "2026-05-22 15:30:00",
            "open": "2900",
            "high": "2950",
            "low": "2880",
            "close": "2940",
            "previous_close": "2920",
            "volume": "1234567",
        },
    )
    monkeypatch.setattr(
        "papertrade_india.providers.twelvedata.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = TwelveDataProvider(api_key="X", exchange="NSE")
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0
    assert q.volume == 1234567


def test_twelvedata_unknown_symbol_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"status": "error", "code": 404, "message": "not found"})
    monkeypatch.setattr(
        "papertrade_india.providers.twelvedata.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = TwelveDataProvider(api_key="X", exchange="NSE")
    assert p.get_quote("NOSUCH") is None


# ── Finnhub ───────────────────────────────────────────────────────────


def test_finnhub_parses_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps(
        {
            "c": 2940.0,
            "o": 2900.0,
            "h": 2950.0,
            "l": 2880.0,
            "pc": 2920.0,
            "t": int(datetime(2026, 5, 22, 10, 0, 0).timestamp()),
        },
    )
    monkeypatch.setattr(
        "papertrade_india.providers.finnhub.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = FinnhubProvider(api_key="X")
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0
    assert q.is_real_time is True


def test_finnhub_unknown_symbol_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"c": 0, "o": 0, "h": 0, "l": 0, "pc": 0, "t": 0})
    monkeypatch.setattr(
        "papertrade_india.providers.finnhub.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(body),
    )
    p = FinnhubProvider(api_key="X")
    assert p.get_quote("NOSUCH") is None


def test_finnhub_requires_api_key() -> None:
    p = FinnhubProvider(api_key=None)
    with pytest.raises(ProviderError, match="API key"):
        p.get_quote("RELIANCE")


# ── NSE Bhavcopy ──────────────────────────────────────────────────────


_BHAV_CSV = (
    " SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE,"
    " LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS,"
    " NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
    "RELIANCE,EQ,22-MAY-2026,2920.0,2900.0,2950.0,2880.0,2940.0,2940.0,2920.0,"
    "1234567,3625.5,5000,500000,40.50\n"
    "TCS,EQ,22-MAY-2026,3500.0,3510.0,3550.0,3490.0,3540.0,3540.0,3520.0,"
    "98765,348.0,2000,30000,30.4\n"
)


def test_bhavcopy_parses_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(_BHAV_CSV),
    )
    p = NSEBhavcopyProvider(max_lookback_days=1)
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0
    assert q.open == 2900.0
    assert q.volume == 1234567
    assert q.source == "nse-bhavcopy"


def test_bhavcopy_unknown_symbol_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(_BHAV_CSV),
    )
    p = NSEBhavcopyProvider(max_lookback_days=1)
    assert p.get_quote("NOSUCH") is None


def test_bhavcopy_caches_per_date(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def _fake(*_a: object, **_kw: object) -> _FakeResponse:
        calls["n"] += 1
        return _FakeResponse(_BHAV_CSV)

    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen", _fake,
    )
    p = NSEBhavcopyProvider(max_lookback_days=1)
    p.get_quote("RELIANCE")
    p.get_quote("TCS")
    p.get_quote("RELIANCE")
    # Three quotes against one cached fetch.
    assert calls["n"] == 1


# Regression: transport failures must surface as ProviderError so a
# circuit breaker can count them; only a missing archive (404, e.g. a
# holiday) or a missing symbol is an empty result.


def _bhav_opener(by_date: dict[str, object]):  # noqa: ANN202
    """Opener keyed on the DDMMYYYY in the URL.

    Each value is either a CSV body or an exception to raise. Dates not
    in the map answer 404 (archive not published).
    """
    from urllib.error import HTTPError

    def _open(req: Any, timeout: float = 0) -> _FakeResponse:
        url = req.full_url if hasattr(req, "full_url") else req
        ddmmyyyy = url.rsplit("_", 1)[-1].removesuffix(".csv")
        outcome = by_date.get(ddmmyyyy)
        if outcome is None:
            raise HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        if isinstance(outcome, BaseException):
            raise outcome
        return _FakeResponse(str(outcome))

    return _open


def _ddmmyyyy(days_back: int) -> str:
    from datetime import date, timedelta

    return (date.today() - timedelta(days=days_back)).strftime("%d%m%Y")


def _http_503() -> BaseException:
    from urllib.error import HTTPError

    return HTTPError("u", 503, "Service Unavailable", {}, None)  # type: ignore[arg-type]


def test_bhavcopy_http_5xx_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        _bhav_opener({_ddmmyyyy(0): _http_503(), _ddmmyyyy(1): _BHAV_CSV}),
    )
    p = NSEBhavcopyProvider(max_lookback_days=3)
    # Must not fall back to yesterday's close on a transport failure.
    with pytest.raises(ProviderError, match="HTTP 503"):
        p.get_quote("RELIANCE")


def test_bhavcopy_network_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.error import URLError

    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        _bhav_opener({_ddmmyyyy(0): URLError("connection refused")}),
    )
    p = NSEBhavcopyProvider(max_lookback_days=3)
    with pytest.raises(ProviderError, match="fetch failed"):
        p.get_quote("RELIANCE")


def test_bhavcopy_all_archives_missing_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        _bhav_opener({}),  # every date 404s
    )
    p = NSEBhavcopyProvider(max_lookback_days=3)
    assert p.get_quote("RELIANCE") is None


def test_bhavcopy_404_today_walks_back_to_yesterday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        _bhav_opener({_ddmmyyyy(1): _BHAV_CSV}),
    )
    p = NSEBhavcopyProvider(max_lookback_days=3)
    q = p.get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0


def test_bhavcopy_history_splits_missing_from_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta

    start = date.today() - timedelta(days=2)
    end = date.today()
    target = "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen"
    # Missing archives and a missing symbol → empty, no raise.
    monkeypatch.setattr(target, _bhav_opener({_ddmmyyyy(1): _BHAV_CSV}))
    p = NSEBhavcopyProvider()
    assert len(p.get_history("RELIANCE", start, end)) == 1
    assert p.get_history("NOSUCH", start, end) == []
    # A 5xx anywhere in the range raises.
    monkeypatch.setattr(target, _bhav_opener({_ddmmyyyy(2): _http_503()}))
    with pytest.raises(ProviderError, match="HTTP 503"):
        NSEBhavcopyProvider().get_history("RELIANCE", start, end)


_HTML_BLOCK = (
    "<html><head><title>Access Denied</title></head>"
    "<body>You don't have permission to access this resource.</body></html>\n"
)


def _counting_bhav_opener(by_date: dict[str, object], counts: dict[str, int]):  # noqa: ANN202
    inner = _bhav_opener(by_date)

    def _open(req: Any, timeout: float = 0) -> _FakeResponse:
        url = req.full_url if hasattr(req, "full_url") else req
        key = url.rsplit("_", 1)[-1].removesuffix(".csv")
        counts[key] = counts.get(key, 0) + 1
        return inner(req, timeout)

    return _open


def test_bhavcopy_non_csv_body_raises_and_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 200 whose body is a block page must not parse to an empty table,
    # be cached for the date, or walk back to yesterday's close.
    counts: dict[str, int] = {}
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        _counting_bhav_opener(
            {_ddmmyyyy(0): _HTML_BLOCK, _ddmmyyyy(1): _BHAV_CSV}, counts,
        ),
    )
    p = NSEBhavcopyProvider(max_lookback_days=3)
    with pytest.raises(ProviderError, match="unexpected"):
        p.get_quote("RELIANCE")
    with pytest.raises(ProviderError, match="unexpected"):
        p.get_quote("RELIANCE")
    assert counts[_ddmmyyyy(0)] == 2  # fetched again: nothing was cached
    assert _ddmmyyyy(1) not in counts  # never walked back


def test_bhavcopy_csv_with_bom_still_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse("﻿" + _BHAV_CSV),
    )
    q = NSEBhavcopyProvider(max_lookback_days=1).get_quote("RELIANCE")
    assert q is not None
    assert q.last == 2940.0


def test_bhavcopy_header_only_csv_is_a_valid_empty_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    header = _BHAV_CSV.splitlines()[0] + "\n"
    monkeypatch.setattr(
        "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen",
        lambda *_a, **_kw: _FakeResponse(header),
    )
    assert NSEBhavcopyProvider(max_lookback_days=1).get_quote("RELIANCE") is None


def test_bhavcopy_history_failure_keeps_fetched_dates_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    d1, d2, d3 = date(2026, 5, 20), date(2026, 5, 21), date(2026, 5, 22)
    k1, k2, k3 = (d.strftime("%d%m%Y") for d in (d1, d2, d3))
    target = "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen"
    counts: dict[str, int] = {}
    monkeypatch.setattr(
        target,
        _counting_bhav_opener({k1: _BHAV_CSV, k2: _BHAV_CSV, k3: _http_503()}, counts),
    )
    p = NSEBhavcopyProvider()
    with pytest.raises(ProviderError, match="HTTP 503"):
        p.get_history("RELIANCE", d1, d3)
    assert counts == {k1: 1, k2: 1, k3: 1}

    # The retry downloads only the date that failed.
    monkeypatch.setattr(
        target,
        _counting_bhav_opener({k1: _BHAV_CSV, k2: _BHAV_CSV, k3: _BHAV_CSV}, counts),
    )
    bars = p.get_history("RELIANCE", d1, d3)
    assert len(bars) == 3
    assert counts == {k1: 1, k2: 1, k3: 2}


def test_bhavcopy_breaker_counts_5xx_not_404(monkeypatch: pytest.MonkeyPatch) -> None:
    from papertrade_india.providers import CircuitBreakerProvider

    target = "papertrade_india.providers.nse_bhavcopy.urllib.request.urlopen"
    # Missing archives: the breaker stays closed and counts nothing.
    monkeypatch.setattr(target, _bhav_opener({}))
    missing = CircuitBreakerProvider(
        NSEBhavcopyProvider(max_lookback_days=2), failure_threshold=2,
    )
    for _ in range(3):
        assert missing.get_quote("RELIANCE") is None
    assert missing.health.state == "closed"
    assert missing.health.total_failures == 0
    # Upstream 5xx: the breaker counts it, and opens at the configured
    # number of consecutive failures (not on the first one).
    monkeypatch.setattr(target, _bhav_opener({_ddmmyyyy(0): _http_503()}))
    failing = CircuitBreakerProvider(
        NSEBhavcopyProvider(max_lookback_days=2), failure_threshold=2,
    )
    # The breaker re-raises the failure rather than turning it into
    # "unknown symbol".
    with pytest.raises(ProviderError, match="HTTP 503"):
        failing.get_quote("RELIANCE")
    assert failing.health.total_failures == 1
    assert failing.health.state == "closed"
    with pytest.raises(ProviderError, match="HTTP 503"):
        failing.get_quote("RELIANCE")
    assert failing.health.total_failures == 2
    assert failing.health.state == "open"


# ── A connection that dies mid-response is a failed call ──────────────


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("connection reset by peer"),
        http.client.IncompleteRead(b"partial"),
    ],
    ids=["reset", "truncated-read"],
)
def test_stooq_broken_connection_raises_provider_error(
    monkeypatch: pytest.MonkeyPatch, error: BaseException,
) -> None:
    def _boom(*_a: object, **_kw: object) -> object:
        raise error

    monkeypatch.setattr(
        "papertrade_india.providers.stooq.urllib.request.urlopen", _boom,
    )
    with pytest.raises(ProviderError, match="fetch failed"):
        StooqProvider().get_quote("RELIANCE")
    with pytest.raises(ProviderError, match="fetch failed"):
        StooqProvider().get_history(
            "RELIANCE", datetime(2026, 5, 21), datetime(2026, 5, 22),
        )
