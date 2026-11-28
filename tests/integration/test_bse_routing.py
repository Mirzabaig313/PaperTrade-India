"""Regression: a BSE broker's default wiring uses BSE market data.

Hermetic: ``yfinance`` is replaced in ``sys.modules`` by a fake whose
prices differ per venue suffix, and the holiday files come from a
per-test directory.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime

import pytest

from papertrade_india import (
    IST,
    Exchange,
    IndiaPaperBroker,
    OrderBookConfig,
    RejectionConfig,
    ReplayClock,
    SettlementConfig,
    SettlementMode,
    SlippageConfig,
)
from papertrade_india.domain.exceptions import MarketClosedError
from papertrade_india.infrastructure import market_hours
from papertrade_india.providers import JugaadDataProvider

# Same ticker, different price on each venue.
_VENUE_PRICES = {"X.NS": 100.0, "X.BO": 120.0}

# A Friday the fixture marks as a BSE-only closure (not an NSE holiday).
_BSE_ONLY_HOLIDAY = date(2026, 3, 6)


@pytest.fixture
def fake_yfinance(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Install a fake ``yfinance``; return the tickers it was asked for."""
    requested: list[str] = []

    class _Ticker:
        def __init__(self, sym: str) -> None:
            requested.append(sym)
            self._sym = sym

        @property
        def fast_info(self) -> dict[str, float]:
            price = _VENUE_PRICES.get(self._sym)
            return {"lastPrice": price} if price is not None else {}

        def history(self, *_a: object, **_kw: object) -> None:
            return None

    mod = types.ModuleType("yfinance")
    mod.Ticker = _Ticker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", mod)
    return requested


def _broker(tmp_path, exchange: Exchange, **overrides: object) -> IndiaPaperBroker:
    kwargs: dict[str, object] = {
        "initial_capital": 1_000_000.0,
        "db_path": tmp_path / f"{exchange.value}.db",
        "account_id": "test",
        "exchange": exchange,
        "enforce_market_hours": False,
        "enforce_fresh_prices": False,
        "order_book_config": OrderBookConfig(enabled=False),
        "settlement_config": SettlementConfig(mode=SettlementMode.T_PLUS_0),
        "rejection_config": RejectionConfig(rate=0.0),
        "slippage_config": SlippageConfig(bps=0.0),
        "mark_to_bid": False,
    }
    kwargs.update(overrides)
    return IndiaPaperBroker(**kwargs)  # type: ignore[arg-type]


def test_bse_broker_fills_at_bse_price(tmp_path, fake_yfinance) -> None:
    broker = _broker(tmp_path, Exchange.BSE)
    order = broker.buy("X", 1)
    assert order.status.value == "filled"
    assert order.filled_avg_price == pytest.approx(120.0)
    assert "X.BO" in fake_yfinance
    assert "X.NS" not in fake_yfinance
    # jugaad-data is NSE-only; it must not be a BSE fallback.
    assert not any(
        isinstance(p, JugaadDataProvider) for p in broker.price_feed.providers
    )


def test_nse_broker_still_fills_at_nse_price(tmp_path, fake_yfinance) -> None:
    broker = _broker(tmp_path, Exchange.NSE)
    order = broker.buy("X", 1)
    assert order.filled_avg_price == pytest.approx(100.0)
    # Only the NSE ticker is ever requested (the fill reads both the
    # quote and the rich quote, for the execution-price band check).
    assert set(fake_yfinance) == {"X.NS"}


def test_injected_feed_is_used_as_is(tmp_path, fake_yfinance) -> None:
    from papertrade_india import PriceFeed

    feed = PriceFeed(short_cache_ttl_seconds=0)  # NSE default chain
    broker = _broker(tmp_path, Exchange.BSE, price_feed=feed)
    assert broker.price_feed is feed


@pytest.fixture
def holiday_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    d = tmp_path / "holidays"
    d.mkdir()
    (d / "nse_holidays_2026.json").write_text(json.dumps({"holidays": []}))
    (d / "bse_holidays_2026.json").write_text(
        json.dumps({"holidays": [_BSE_ONLY_HOLIDAY.isoformat()]}),
    )
    monkeypatch.setattr(market_hours, "DEFAULT_HOLIDAYS_DIR", d, raising=False)
    return d


def test_default_bse_calendar_honours_bse_only_closure(
    tmp_path, fake_yfinance, holiday_dir,
) -> None:
    clock = ReplayClock(datetime(2026, 3, 6, 10, 0, tzinfo=IST))
    bse = _broker(tmp_path, Exchange.BSE, clock=clock, enforce_market_hours=True)
    nse = _broker(tmp_path, Exchange.NSE, clock=clock, enforce_market_hours=True)

    assert not bse.calendar.is_trading_day(_BSE_ONLY_HOLIDAY)
    assert nse.calendar.is_trading_day(_BSE_ONLY_HOLIDAY)

    with pytest.raises(MarketClosedError):
        bse.buy("X", 1)
    assert nse.buy("X", 1).status.value == "filled"
