"""Symbol arguments are normalized at every public lookup and write.

Orders store the normalized symbol (stripped, upper-cased), so a lookup
or corporate action typed as ``" reliance "`` must reach the
``RELIANCE`` position rather than miss it or write a stray row.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    OrderBookConfig,
    OrderSide,
    OrderType,
    PriceFeed,
)
from papertrade_india.corporate_actions import store as ca_store
from papertrade_india.providers import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)

pytestmark = pytest.mark.integration

_TYPED = " reliance "


def test_get_position_normalizes_symbol(broker):
    broker.buy("RELIANCE", 10)
    pos = broker.get_position(_TYPED)
    assert pos is not None
    assert pos.symbol == "RELIANCE"
    assert pos.qty == 10


def test_basis_breakdown_normalizes_symbol(broker):
    broker.buy("RELIANCE", 10)
    breakdown = broker.get_position_basis_breakdown(_TYPED)
    assert breakdown is not None
    assert breakdown["qty"] == 10
    # The ledger side is filtered by the normalized symbol too.
    assert breakdown["ledger_buy_principal"] == pytest.approx(10 * 2500.0)


def _actions(broker) -> list[tuple[str, str]]:
    with broker.persistence.read() as conn:
        return [
            (r["symbol"], r["action_type"]) for r in conn.execute(
                "SELECT symbol, action_type FROM corporate_actions "
                "ORDER BY applied_at, rowid"
            ).fetchall()
        ]


def test_split_and_bonus_normalize_symbol(broker):
    broker.buy("RELIANCE", 10)
    broker.apply_split(_TYPED, ratio_num=2, ratio_den=1)
    assert broker.get_position("RELIANCE").qty == pytest.approx(20)
    broker.apply_bonus(_TYPED, ratio_num=1, ratio_den=1)
    assert broker.get_position("RELIANCE").qty == pytest.approx(40)
    assert _actions(broker) == [("RELIANCE", "split"), ("RELIANCE", "bonus")]


def test_dividend_normalizes_symbol(broker):
    broker.buy("RELIANCE", 10)
    cash_before = broker.get_account().cash
    broker.apply_dividend(_TYPED, amount_per_share=5.0)
    assert broker.get_account().cash == pytest.approx(cash_before + 50.0)
    movements = [m for m in broker.get_cash_movements() if m.reason == "dividend"]
    assert [m.symbol for m in movements] == ["RELIANCE"]
    assert _actions(broker) == [("RELIANCE", "dividend")]
    assert broker.verify_cash_invariant()


def test_rights_subscription_normalizes_symbol(broker):
    broker.buy("RELIANCE", 10)
    broker.apply_rights(_TYPED, ratio_num=1, ratio_den=2,
                        subscription_price=2000.0, subscribe=True)
    assert broker.get_position("RELIANCE").qty == pytest.approx(15)
    assert _actions(broker) == [("RELIANCE", "rights")]
    assert broker.verify_cash_invariant()


def test_corporate_action_listing_normalizes_symbol(broker):
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    with broker.persistence.read() as conn:
        found = ca_store.list_for_symbol(conn, _TYPED)
    assert [a.symbol for a in found] == ["RELIANCE"]


class _RichProvider(MarketDataProvider):
    def __init__(self, quotes: dict[str, MarketQuote]) -> None:
        self.quotes = quotes

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="stub-rich", description="test stub",
            capabilities=ProviderCapability.LAST_PRICE | ProviderCapability.QUOTE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return self.quotes.get(symbol)


def test_queue_position_normalizes_symbol(tmp_path):
    quotes = {"RELIANCE": MarketQuote(
        last=2500.0, timestamp=datetime.now(), bid=2499.95, ask=2500.05,
        volume=10_000, source="t",
    )}
    broker = IndiaPaperBroker(
        initial_capital=1_000_000, db_path=tmp_path / "queue.db",
        price_feed=PriceFeed(providers=[_RichProvider(quotes)],
                             short_cache_ttl_seconds=0),
        enforce_market_hours=False,
        order_book_config=OrderBookConfig(
            enabled=True, levels=3, depth_pct_of_adv=0.01,
        ),
    )
    broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT, limit_price=2499.95)
    canonical = broker.get_queue_position("RELIANCE", OrderSide.BUY, 2499.95)
    assert canonical is not None
    assert broker.get_queue_position(_TYPED, OrderSide.BUY, 2499.95) == canonical
