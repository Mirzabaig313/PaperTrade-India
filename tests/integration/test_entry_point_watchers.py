"""The Streamlit app and the MCP server example run a limit-order watcher.

Both entry points are loaded from their files and driven headless: no
Streamlit, no MCP client, no network. Each builds its broker and watcher
through its own construction function; the tests pass a stub feed and
drive the unstarted watcher with ``tick()``.
"""

from __future__ import annotations

import atexit
import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from papertrade_india import (
    IST,
    LatencyConfig,
    LimitOrderWatcher,
    NSECalendar,
    OrderStatus,
    PriceFeed,
    RejectionConfig,
    ReplayClock,
)

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]


def _load(path: Path, name: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def app():  # noqa: ANN201
    return _load(_ROOT / "app.py", "_papertrade_streamlit_app")


@pytest.fixture
def mcp_example():  # noqa: ANN201
    return _load(_ROOT / "examples" / "05_mcp_server.py", "_papertrade_mcp_example")


def _feed(stub_provider) -> PriceFeed:
    return PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)


# ── Streamlit app ────────────────────────────────────────────────


def _app_broker(app, tmp_path, stub_provider, **kw):  # noqa: ANN001, ANN202
    return app.make_broker_and_watcher(
        price_feed=_feed(stub_provider),
        calendar=NSECalendar(),
        db_path=tmp_path / "ui.db",
        start=False,
        **kw,
    )


def test_app_imports_without_streamlit_or_running_the_ui(monkeypatch):
    # Importing the launcher builds nothing and needs no Streamlit.
    monkeypatch.setitem(sys.modules, "streamlit", None)  # import fails
    module = _load(_ROOT / "app.py", "_papertrade_app_nostreamlit")
    assert callable(module.make_broker_and_watcher)
    assert not hasattr(module, "broker")


def test_app_limit_order_fills_through_its_watcher(app, tmp_path, stub_provider):
    broker, watcher = _app_broker(app, tmp_path, stub_provider)
    assert isinstance(watcher, LimitOrderWatcher)
    assert watcher.broker is broker
    assert not watcher.is_alive()

    stub_provider.set("RELIANCE", 2500.0)
    order = app.place_order(broker, "RELIANCE", 1, "BUY", "LIMIT", 2400.0)
    assert order.status == OrderStatus.PENDING

    assert watcher.tick() == 0          # market above the limit
    stub_provider.set("RELIANCE", 2390.0)
    assert watcher.tick() == 1
    assert broker.get_order(order.id).status == OrderStatus.FILLED
    assert broker.get_position("RELIANCE").qty == 1


def test_app_resting_limit_order_can_be_cancelled(app, tmp_path, stub_provider):
    broker, watcher = _app_broker(app, tmp_path, stub_provider)
    stub_provider.set("RELIANCE", 2500.0)
    order = app.place_order(broker, "RELIANCE", 1, "BUY", "LIMIT", 2400.0)
    assert watcher.tick() == 0

    # The UI's "Cancel all pending" button.
    assert broker.cancel_all_orders() == 1
    stub_provider.set("RELIANCE", 2390.0)
    assert watcher.tick() == 0
    assert broker.get_order(order.id).status == OrderStatus.CANCELLED
    assert broker.get_position("RELIANCE") is None


def test_app_watcher_interval_is_configurable(app, tmp_path, stub_provider, monkeypatch):
    monkeypatch.delenv(app.WATCHER_INTERVAL_ENV, raising=False)
    assert app.watcher_interval() == 5.0
    monkeypatch.setenv(app.WATCHER_INTERVAL_ENV, "2.5")
    assert app.watcher_interval() == 2.5
    _, watcher = _app_broker(app, tmp_path, stub_provider)
    assert watcher.interval == 2.5
    _, watcher = _app_broker(app, tmp_path, stub_provider, interval_seconds=7)
    assert watcher.interval == 7
    for bad in ("soon", "0", "-1"):
        monkeypatch.setenv(app.WATCHER_INTERVAL_ENV, bad)
        assert app.watcher_interval() == 5.0


def test_app_started_watcher_stops_cleanly(app, tmp_path, stub_provider):
    broker, watcher = app.make_broker_and_watcher(
        price_feed=_feed(stub_provider), calendar=NSECalendar(),
        db_path=tmp_path / "ui.db", interval_seconds=3600,
    )
    try:
        assert watcher.is_alive()
        assert watcher.daemon
    finally:
        app.stop_watcher(watcher)
        atexit.unregister(app.stop_watcher)
    assert not watcher.is_alive()


# ── MCP server example ───────────────────────────────────────────


def _mcp_broker(mcp_example, tmp_path, stub_provider):  # noqa: ANN001, ANN202
    clock = ReplayClock(datetime(2026, 5, 19, 12, 0, tzinfo=IST))  # a Tuesday
    broker, watcher = mcp_example.make_broker_and_watcher(
        db_path=str(tmp_path / "mcp.db"),
        start=False,
        price_feed=_feed(stub_provider),
        clock=clock,
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )
    tools = {fn.__name__: fn for fn in mcp_example.make_tools(broker)}
    return broker, watcher, tools, clock


def test_mcp_example_imports_without_fastmcp(monkeypatch):
    monkeypatch.setitem(sys.modules, "fastmcp", None)  # import fails
    module = _load(_ROOT / "examples" / "05_mcp_server.py", "_papertrade_mcp_nofastmcp")
    assert callable(module.make_broker_and_watcher)
    with pytest.raises(SystemExit, match="pip install"):
        module.build_server(object())


def test_mcp_limit_order_fills_through_its_watcher(mcp_example, tmp_path, stub_provider):
    broker, watcher, tools, clock = _mcp_broker(mcp_example, tmp_path, stub_provider)
    assert watcher.broker is broker
    assert not watcher.is_alive()

    stub_provider.set("RELIANCE", 2500.0)
    placed = tools["buy_limit"]("RELIANCE", 1, 2400.0)
    assert placed["status"] == OrderStatus.PENDING.value

    assert watcher.tick() == 0
    stub_provider.set("RELIANCE", 2390.0)
    clock.advance(timedelta(seconds=5))
    assert watcher.tick() == 1
    assert broker.get_order(placed["order_id"]).status == OrderStatus.FILLED
    assert [p["qty"] for p in tools["get_positions"]()] == [1]


def test_mcp_resting_limit_order_can_be_cancelled(mcp_example, tmp_path, stub_provider):
    broker, watcher, tools, clock = _mcp_broker(mcp_example, tmp_path, stub_provider)
    stub_provider.set("RELIANCE", 2500.0)
    placed = tools["buy_limit"]("RELIANCE", 1, 2400.0)
    assert watcher.tick() == 0

    assert tools["cancel_all_orders"]() == {"cancelled": 1}
    stub_provider.set("RELIANCE", 2390.0)
    clock.advance(timedelta(seconds=5))
    assert watcher.tick() == 0
    assert broker.get_order(placed["order_id"]).status == OrderStatus.CANCELLED
    assert tools["get_positions"]() == []


def test_mcp_watcher_interval_is_configurable(mcp_example, tmp_path, monkeypatch):
    monkeypatch.setenv(mcp_example.WATCHER_INTERVAL_ENV, "1.5")
    _, watcher = mcp_example.make_broker_and_watcher(
        db_path=str(tmp_path / "mcp.db"), start=False,
        price_feed=PriceFeed(providers=[]),
    )
    assert watcher.interval == 1.5
    monkeypatch.setenv(mcp_example.WATCHER_INTERVAL_ENV, "nope")
    assert mcp_example.watcher_interval() == 5.0


def test_mcp_started_watcher_stops_cleanly(mcp_example, tmp_path):
    _, watcher = mcp_example.make_broker_and_watcher(
        db_path=str(tmp_path / "mcp.db"), interval_seconds=3600,
        price_feed=PriceFeed(providers=[]),
    )
    try:
        assert watcher.is_alive()
    finally:
        mcp_example.stop_watcher(watcher)
        atexit.unregister(mcp_example.stop_watcher)
    assert not watcher.is_alive()


def test_mcp_server_registers_every_tool(mcp_example, tmp_path, stub_provider):
    pytest.importorskip("fastmcp")
    import asyncio

    broker, _, tools, _ = _mcp_broker(mcp_example, tmp_path, stub_provider)
    server = mcp_example.build_server(broker)
    listed = asyncio.run(server.list_tools())
    assert {t.name for t in listed} == set(tools)
