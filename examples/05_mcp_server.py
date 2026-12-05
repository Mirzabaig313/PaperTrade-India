"""Expose the broker as an MCP server so any LLM agent can use it.

Run from a source checkout or an unpacked source distribution (the
examples are not installed with the package)::

    pip install 'papertrade-india[mcp]'
    python examples/05_mcp_server.py

Then point your MCP client (Claude Desktop, Cursor, custom agent) at the
running server. The agent can now buy/sell/inspect via tool calls.

A limit-order watcher runs in the background for as long as the server
does, so a limit order placed with ``buy_limit`` fills when the market
reaches its price (and DAY orders expire at the close). It polls every
5 seconds; set ``PAPERTRADE_INDIA_WATCHER_INTERVAL`` (seconds) to change
that. It is stopped when the server exits.

This validates the pattern shown by ``Open-Agent-Tools/open-paper-trading-mcp``:
paper trading platforms are an excellent fit for the MCP protocol because
LLMs need a sandboxed environment to act safely.
"""

from __future__ import annotations

import atexit
import logging
import os
from collections.abc import Callable

from papertrade_india import IndiaPaperBroker, LimitOrderWatcher, OrderType

# Seconds between limit-order watcher ticks, unless overridden by the
# environment variable below.
WATCHER_INTERVAL_ENV = "PAPERTRADE_INDIA_WATCHER_INTERVAL"
DEFAULT_WATCHER_INTERVAL = 5.0

logger = logging.getLogger(__name__)


def watcher_interval() -> float:
    """Watcher poll interval in seconds.

    Read from ``PAPERTRADE_INDIA_WATCHER_INTERVAL``; a missing, invalid or
    non-positive value gives the default of 5 seconds.
    """
    raw = os.environ.get(WATCHER_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_WATCHER_INTERVAL
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value > 0:
        return value
    logger.warning(
        "Ignoring %s=%r (expected a positive number of seconds); using %ss",
        WATCHER_INTERVAL_ENV, raw, DEFAULT_WATCHER_INTERVAL,
    )
    return DEFAULT_WATCHER_INTERVAL


def stop_watcher(watcher: LimitOrderWatcher, timeout: float = 5.0) -> None:
    """Stop ``watcher`` and wait up to ``timeout`` seconds for it to finish."""
    watcher.stop()
    if watcher.is_alive():
        watcher.join(timeout)


def make_broker_and_watcher(
    *,
    db_path: str = "examples/_local/mcp.db",
    interval_seconds: float | None = None,
    start: bool = True,
    **broker_kwargs: object,
) -> tuple[IndiaPaperBroker, LimitOrderWatcher]:
    """Build the server's broker and the limit-order watcher that drives it.

    ``broker_kwargs`` go to :class:`IndiaPaperBroker` (a test passes a stub
    ``price_feed`` and a clock). ``interval_seconds`` defaults to
    :func:`watcher_interval`. With ``start=True`` the watcher thread is
    started and stopped again when the process exits; with
    ``start=False`` it is returned unstarted, to be driven with
    ``watcher.tick()``. Needs no MCP library.
    """
    broker = IndiaPaperBroker(
        initial_capital=broker_kwargs.pop("initial_capital", 1_000_000),
        db_path=db_path,
        account_id=broker_kwargs.pop("account_id", "mcp-agent"),
        **broker_kwargs,
    )
    watcher = LimitOrderWatcher(
        broker,
        interval_seconds=(
            interval_seconds if interval_seconds is not None else watcher_interval()
        ),
    )
    if start:
        watcher.start()
        atexit.register(stop_watcher, watcher)
    return broker, watcher


def make_tools(broker: IndiaPaperBroker) -> list[Callable[..., object]]:
    """The MCP tools as plain functions bound to ``broker``.

    Each function's name, signature and docstring become the tool's name,
    schema and description. Needs no MCP library, so they can be called
    directly.
    """

    def buy(symbol: str, qty: float) -> dict:
        """Buy shares on NSE at current market price.

        Returns the filled order details.
        """
        order = broker.buy(symbol, qty)
        return {
            "order_id": order.id,
            "status": order.status.value,
            "fill_price": order.filled_avg_price,
            "fees": order.fees_paid,
        }

    def sell(symbol: str, qty: float) -> dict:
        """Sell shares on NSE at current market price."""
        order = broker.sell(symbol, qty)
        return {
            "order_id": order.id,
            "status": order.status.value,
            "fill_price": order.filled_avg_price,
            "fees": order.fees_paid,
            "realized_pl": order.realized_pl,
        }

    def buy_limit(symbol: str, qty: float, limit_price: float) -> dict:
        """Place a limit buy order. It will fill when the market reaches ``limit_price``."""
        order = broker.buy(
            symbol, qty,
            order_type=OrderType.LIMIT,
            limit_price=limit_price,
        )
        return {
            "order_id": order.id,
            "status": order.status.value,
            "limit_price": order.limit_price,
        }

    def get_positions() -> list[dict]:
        """List all current positions with P&L."""
        return [
            {
                "symbol": p.symbol,
                "qty": p.qty,
                "avg_cost": p.avg_cost,
                "current_price": p.current_price,
                "market_value": p.market_value,
                "unrealized_pl": p.unrealized_pl,
                "unrealized_pl_percent": p.unrealized_pl_percent,
            }
            for p in broker.get_positions()
        ]

    def get_account() -> dict:
        """Account summary: cash, equity, P&L."""
        a = broker.get_account()
        return {
            "account_id": a.account_id,
            "equity": a.equity,
            "cash": a.cash,
            "portfolio_value": a.portfolio_value,
            "buying_power": a.buying_power,
            "realized_pl_total": a.realized_pl_total,
            "unrealized_pl_total": a.unrealized_pl_total,
            "currency": a.currency,
        }

    def cancel_all_orders() -> dict:
        """Cancel all pending orders. Returns the count cancelled."""
        return {"cancelled": broker.cancel_all_orders()}

    # Tier-3 surfaces.

    def get_session_phase() -> dict:
        """Current NSE session phase (PRE_OPEN / REGULAR / POST_CLOSE / CLOSED).

        Useful as a guard before submitting market orders — only REGULAR
        accepts market fills; LIMIT orders queue in any phase.
        """
        return {"phase": broker.current_session_phase().value}

    def get_cash_ledger(limit: int = 50) -> list[dict]:
        """Recent immutable cash-movement rows, newest first.

        Each row is one of: initial_capital, buy_principal, buy_fees,
        sell_principal, sell_fees, dividend, adjustment.
        """
        return [
            {
                "recorded_at": m.recorded_at.isoformat(),
                "amount": m.amount,
                "reason": m.reason,
                "symbol": m.symbol,
                "order_id": m.order_id,
                "notes": m.notes,
            }
            for m in broker.get_cash_movements(limit=limit)
        ]

    def get_recent_events(limit: int = 50, event_type: str | None = None) -> list[dict]:
        """Recent broker events from the persisted log.

        Filter by ``event_type`` (e.g. ``"order_filled"``) when set.
        """
        types = (event_type,) if event_type else None
        return [
            {
                "recorded_at": e.recorded_at.isoformat(),
                "event_type": e.event_type,
                "order_id": e.order_id,
                "payload": e.payload,
            }
            for e in broker.get_events(limit=limit, event_types=types)
        ]

    def verify_cash_invariant() -> dict:
        """Audit hook: assert ``account.cash == sum(cash_movements)``.

        Returns a structured result. False here indicates a bug — the
        package's tests prevent this from happening, but exposing the
        check lets an autonomous agent self-audit.
        """
        return {"holds": broker.verify_cash_invariant()}

    return [buy, sell, buy_limit, get_positions, get_account, cancel_all_orders, get_session_phase, get_cash_ledger, get_recent_events, verify_cash_invariant]


def build_server(broker: IndiaPaperBroker):  # noqa: ANN201 — FastMCP is optional
    """A FastMCP server exposing :func:`make_tools` for ``broker``."""
    try:
        from fastmcp import FastMCP
    except ImportError as e:
        raise SystemExit(
            "Install MCP extras first: pip install 'papertrade-india[mcp]'"
        ) from e

    mcp = FastMCP("papertrade-india")
    for tool in make_tools(broker):
        mcp.tool()(tool)
    return mcp


def main() -> None:
    broker, watcher = make_broker_and_watcher()
    try:
        build_server(broker).run()
    finally:
        stop_watcher(watcher)


if __name__ == "__main__":  # pragma: no cover
    main()
