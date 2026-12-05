"""Streamlit console for the papertrade-india simulation.

A local trading-style UI: a dashboard, an order ticket, an editable
watchlist, and an order/position blotter — all driving the real broker.

Run it from a source checkout or an unpacked source distribution (this
file is not installed with the package):

    pip install "papertrade-india[ui]"      # streamlit + the broker
    streamlit run app.py

Smoke-check the wiring without the UI (no streamlit needed):

    python app.py --check

Notes
-----
- State persists in a local SQLite file (``data/india_paper_ui.db``).
- Prices come from a resilient feed: Upstox (live, if
  ``UPSTOX_ACCESS_TOKEN`` is set — any NSE symbol via the instrument
  master) → yfinance → jugaad, each behind a circuit breaker.
- Market-hours / fresh-price gating are OFF so you can test fills any
  time. Flip them on in ``make_broker`` to simulate production.
- A limit-order watcher runs in the background, once per process, so a
  limit order fills when the market crosses its price. It polls every
  5 seconds; set ``PAPERTRADE_INDIA_WATCHER_INTERVAL`` (seconds) to
  change that. It stops when the process exits.
- Paper-trading only. Not investment advice.
"""

from __future__ import annotations

import atexit
import logging
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

_DB_PATH = _ROOT / "data" / "india_paper_ui.db"
_DEFAULT_WATCHLIST = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]

# Seconds between limit-order watcher ticks, unless overridden by the
# environment variable below.
WATCHER_INTERVAL_ENV = "PAPERTRADE_INDIA_WATCHER_INTERVAL"
DEFAULT_WATCHER_INTERVAL = 5.0

logger = logging.getLogger("app")


# ── Env + broker construction ─────────────────────────────────────────

def _load_env() -> None:
    """Load KEY=VALUE pairs from the .env next to this file."""
    from papertrade_india import load_env

    load_env(_ROOT / ".env")


def make_broker(*, price_feed=None, calendar=None, db_path=None):
    """Broker with a resilient multi-provider feed (Upstox → yf → jugaad).

    With no arguments this is the UI's live broker: it loads ``.env``,
    builds the live feed and the live holiday calendar, and opens
    ``data/india_paper_ui.db``. Pass ``price_feed``, ``calendar`` or
    ``db_path`` to replace any of them (tests use a stub feed, the
    bundled calendar and a temporary database).
    """
    from papertrade_india import (
        NSECalendar,
        UpstoxHolidayProvider,
        quickstart,
        resilient_feed,
    )

    if price_feed is None:
        _load_env()
        from papertrade_india.price_feed import JugaadDataProvider, YFinanceProvider
        from papertrade_india.providers import UpstoxInstrumentMaster, UpstoxProvider

        providers = []
        if os.environ.get("UPSTOX_ACCESS_TOKEN"):
            # Auto-resolve any NSE symbol → instrument_key via the master.
            master = UpstoxInstrumentMaster()
            providers.append(UpstoxProvider(resolve=master.resolve))
        providers += [YFinanceProvider("NS"), JugaadDataProvider()]
        price_feed = resilient_feed(providers)
    if calendar is None:
        # Live NSE holiday calendar (Upstox public API, cached,
        # offline-safe fallback to the bundled JSON).
        calendar = NSECalendar(holiday_provider=UpstoxHolidayProvider())
    db_path = Path(db_path) if db_path is not None else _DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return quickstart(
        db_path=str(db_path),
        symbol_master=None,          # allow any symbol
        enforce_market_hours=False,  # fill any time (incl. weekends)
        enforce_fresh_prices=False,
        price_feed=price_feed,
        calendar=calendar,
    )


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


def stop_watcher(watcher, timeout: float = 5.0) -> None:
    """Stop ``watcher`` and wait up to ``timeout`` seconds for it to finish."""
    watcher.stop()
    if watcher.is_alive():
        watcher.join(timeout)


def make_broker_and_watcher(
    *,
    price_feed=None,
    calendar=None,
    db_path=None,
    interval_seconds: float | None = None,
    start: bool = True,
):
    """Build the broker and the limit-order watcher that drives it.

    Returns ``(broker, watcher)``. ``price_feed``, ``calendar`` and
    ``db_path`` go to :func:`make_broker`. ``interval_seconds`` defaults
    to :func:`watcher_interval`. With ``start=True`` the watcher thread
    is started and stopped again when the process exits; with
    ``start=False`` it is returned unstarted, so a caller (or a test) can
    drive it with ``watcher.tick()``.

    Call this once per process: the Streamlit UI caches the result with
    ``st.cache_resource`` so a rerun never starts a second watcher.
    """
    from papertrade_india import LimitOrderWatcher

    broker = make_broker(price_feed=price_feed, calendar=calendar, db_path=db_path)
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


# ── Watchlist: SQLite-backed (via the broker) ─────────────────────────

def seed_watchlist(broker) -> None:
    """Seed the default watchlist on an empty (first-run) DB."""
    if not broker.get_watchlist():
        broker.set_watchlist(_DEFAULT_WATCHLIST)


# ── Orders ────────────────────────────────────────────────────────────

def place_order(broker, symbol: str, qty: float, side: str, otype: str, limit: float):
    """Submit the order ticket: ``side`` BUY/SELL, ``otype`` MARKET/LIMIT."""
    from papertrade_india import OrderType

    fn = broker.buy if side == "BUY" else broker.sell
    kwargs = {"order_type": OrderType[otype]}
    if otype == "LIMIT":
        kwargs["limit_price"] = limit or None
    return fn(symbol, float(qty), **kwargs)


# ── Self-check (python app.py --check) — no streamlit ─────────────────

def _self_check() -> None:
    from papertrade_india import OrderStatus

    broker = make_broker()
    acct = broker.get_account()
    assert acct.equity > 0, "account should open with positive equity"
    order = broker.buy("RELIANCE", 1)
    assert order.status in (
        OrderStatus.FILLED, OrderStatus.PENDING, OrderStatus.REJECTED,
    ), f"unexpected status {order.status}"
    broker.set_watchlist(_DEFAULT_WATCHLIST)
    assert broker.get_watchlist(), "watchlist round-trip failed"
    print("self-check OK:")
    print(f"  equity={acct.equity:.2f} cash={acct.cash:.2f}")
    print(f"  order {order.id[:8]}: {order.status.value} "
          f"@{order.filled_avg_price} fees={order.fees_paid}")


# ── Streamlit UI ──────────────────────────────────────────────────────

def _run_ui() -> None:
    """The Streamlit page. ``streamlit run app.py`` calls this on every rerun."""
    import streamlit as st

    from papertrade_india import OrderStatus
    from papertrade_india.domain.exceptions import IndiaPaperBrokerError

    st.set_page_config(page_title="papertrade-india", page_icon="📈", layout="wide")

    @st.cache_resource
    def _broker_and_watcher():
        # Cached for the life of the server process, so the watcher is
        # started once however often the script reruns.
        return make_broker_and_watcher()

    broker, _watcher = _broker_and_watcher()
    seed_watchlist(broker)

    def _quote(symbol: str):
        """Best-effort live quote; returns MarketQuote or None (logged)."""
        try:
            return broker.price_feed.get_market_quote(symbol)
        except Exception as e:  # noqa: BLE001
            logger.debug("quote failed for %s: %s", symbol, e)
            return None

    def _place(symbol: str, qty: float, side: str, otype: str, limit: float):
        return place_order(broker, symbol, qty, side, otype, limit)

    st.title("📈 papertrade-india")
    st.caption("Paper-trading simulation. Not investment advice — personal use.")

    acct = broker.get_account()
    m = st.columns(6)
    m[0].metric("Equity", f"₹{acct.equity:,.0f}")
    m[1].metric("Cash", f"₹{acct.cash:,.0f}")
    m[2].metric("Buying power", f"₹{acct.buying_power:,.0f}")
    m[3].metric("Holdings", f"₹{acct.portfolio_value:,.0f}")
    m[4].metric("Realized P&L", f"₹{acct.realized_pl_total:,.0f}")
    m[5].metric("Unrealized P&L", f"₹{acct.unrealized_pl_total:,.0f}")

    tab_dash, tab_trade, tab_watch, tab_orders = st.tabs(
        ["Dashboard", "Trade", "Watchlist", "Orders"]
    )

    # ── Dashboard ─────────────────────────────────────────────────────────
    with tab_dash:
        st.subheader("Positions")
        positions = broker.get_positions()
        if positions:
            st.dataframe(
                [
                    {
                        "Symbol": p.symbol, "Qty": p.qty,
                        "Avg cost": round(p.avg_cost, 2),
                        "Price": round(p.current_price, 2),
                        "Mkt value": round(p.market_value, 2),
                        "Unreal P&L": round(p.unrealized_pl, 2),
                        "P&L %": round(p.unrealized_pl_percent, 2),
                        "Basis": p.mark_basis,
                        "Stale": p.current_price_stale,
                    }
                    for p in positions
                ],
                use_container_width=True, hide_index=True,
            )
        else:
            st.info("No open positions.")

        st.subheader("Watchlist prices")
        if st.button("Refresh prices"):
            st.rerun()
        rows = []
        for sym in broker.get_watchlist():
            q = _quote(sym)
            rows.append({
                "Symbol": sym,
                "Last": round(q.last, 2) if q else None,
                "Bid": round(q.bid, 2) if q and q.bid else None,
                "Ask": round(q.ask, 2) if q and q.ask else None,
                "Source": q.source if q else "—",
                "Real-time": q.is_real_time if q else None,
            })
        if rows:
            st.dataframe(rows, use_container_width=True, hide_index=True)

    # ── Trade ─────────────────────────────────────────────────────────────
    with tab_trade:
        st.subheader("Order ticket")
        wl = broker.get_watchlist()
        pick = st.selectbox("Symbol (from watchlist)", ["— type below —", *wl])
        typed = st.text_input("…or type any NSE symbol", value="").strip().upper()
        symbol = typed or (pick if pick != "— type below —" else "")

        if symbol:
            q = _quote(symbol)
            if q:
                st.caption(
                    f"{symbol}: last ₹{q.last:,.2f} "
                    f"(bid {q.bid} / ask {q.ask}) · {q.source} · "
                    f"{'live' if q.is_real_time else 'delayed/cache'}"
                )
            else:
                st.caption(f"{symbol}: no quote available")

        with st.form("ticket"):
            c1, c2, c3, c4 = st.columns(4)
            qty = c1.number_input("Qty", min_value=1, value=1, step=1)
            side = c2.selectbox("Side", ["BUY", "SELL"])
            otype = c3.selectbox("Type", ["MARKET", "LIMIT"])
            limit = c4.number_input("Limit ₹", min_value=0.0, value=0.0, step=1.0)
            go = st.form_submit_button("Submit order", type="primary")

        if go:
            if not symbol:
                st.warning("Pick or type a symbol first.")
            else:
                try:
                    o = _place(symbol, qty, side, otype, limit)
                    if o.status == OrderStatus.REJECTED:
                        st.error(f"Rejected: {o.rejection_reason}")
                    else:
                        st.success(
                            f"{side} {qty} {symbol} → {o.status.value} "
                            f"@ ₹{o.filled_avg_price or o.limit_price} "
                            f"(fees ₹{o.fees_paid:.2f})"
                        )
                except IndiaPaperBrokerError as e:
                    st.error(f"{type(e).__name__}: {e}")
                except Exception as e:  # noqa: BLE001
                    st.error(f"Unexpected: {type(e).__name__}: {e}")

    # ── Watchlist (add / edit / remove) ───────────────────────────────────
    with tab_watch:
        st.subheader("Edit watchlist")
        st.caption(
            "Add a row and type any NSE symbol. Saved symbols appear in the "
            "Dashboard price board and the Trade dropdown."
        )
        current = broker.get_watchlist()
        edited = st.data_editor(
            [{"Symbol": s} for s in current],
            num_rows="dynamic",
            use_container_width=True,
            hide_index=True,
            key="wl_editor",
        )
        if st.button("Save watchlist", type="primary"):
            syms = [r.get("Symbol", "") for r in edited]
            broker.set_watchlist(syms)
            st.success("Watchlist saved.")
            st.rerun()

    # ── Orders ────────────────────────────────────────────────────────────
    with tab_orders:
        top = st.columns([3, 1])
        top[0].subheader("Orders")
        if top[1].button("Cancel all pending"):
            n = broker.cancel_all_orders()
            st.success(f"Cancelled {n} order(s).")
            st.rerun()
        orders = broker.get_orders(limit=100)
        if orders:
            st.dataframe(
                [
                    {
                        "ID": o.id[:8], "Symbol": o.symbol, "Side": o.side.value,
                        "Type": o.order_type.value, "Qty": o.qty,
                        "Status": o.status.value, "Filled@": o.filled_avg_price,
                        "Limit": o.limit_price, "Fees": round(o.fees_paid, 2),
                        "Realized P&L": round(o.realized_pl, 2),
                        "Created": o.created_at.strftime("%m-%d %H:%M:%S"),
                    }
                    for o in orders
                ],
                use_container_width=True, hide_index=True,
            )
        else:
            st.info("No orders yet.")


if __name__ == "__main__":
    # ``streamlit run app.py`` executes this file as ``__main__`` too.
    if "--check" in sys.argv:
        _self_check()
        sys.exit(0)
    _run_ui()
