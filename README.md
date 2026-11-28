<div align="center">

# PaperTrade-India

**A production-grade simulated broker for NSE & BSE paper trading.**

Realistic Indian-market order execution — fees, T+1 settlement, tick/lot/band
rules, and live prices — behind a clean, Alpaca-style Python API.

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Status](https://img.shields.io/badge/status-alpha-orange)
![Tests](https://img.shields.io/badge/tests-passing-brightgreen)

[Quickstart](QUICKSTART.md) · [Examples](examples/) · [Changelog](CHANGELOG.md) · [Report a bug](../../issues)

</div>

---

## Overview

No Indian broker offers a programmatic paper-trading API. **PaperTrade-India**
fills that gap: a simulated NSE/BSE broker that models the parts of real
trading that actually move your P&L — statutory fees, T+1 settlement,
price bands, slippage, and market impact — while exposing the same
method surface as an Alpaca-style trading client, so you can build and
test strategies without touching real capital or rewriting your code.

```python
from papertrade_india import IndiaPaperBroker

broker = IndiaPaperBroker(initial_capital=1_000_000)
order = broker.buy("RELIANCE", 10)
print(order.filled_avg_price, order.fees_paid)
```

> **Status:** alpha (pre-1.0). The public API is stable enough to build on,
> but minor releases may introduce breaking changes until 1.0.

## Why

| Platform | Paper trading | API access |
|:---|:---:|:---:|
| Zerodha Kite | ❌ | ❌ |
| Upstox | ⚠️ mock only | ⚠️ mock only |
| Angel One SmartAPI | ❌ | ❌ |
| Dhan / Fyers / Shoonya | ❌ | ❌ |
| **papertrade-india** | ✅ | ✅ |

## Features

**Execution realism** — all on by default, so a fresh broker behaves like a real retail account:

- **Indian fee model** — brokerage, STT, exchange charges, GST, SEBI
  charges, stamp duty, and DP charges, configurable per broker and
  date-versioned for mid-year statutory changes.
- **T+1 settlement** with deliverable-quantity enforcement, plus same-day
  intraday round-trips via `ProductType.INTRADAY` and 15:15 auto-square-off.
- **Tick / lot / price-band rules** — orders snap to the symbol's tick, and
  both order prices and execution prices are held inside the daily band.
- **Order types** — market, limit, `STOP_MARKET`, `STOP_LIMIT`, and
  `BRACKET` with full OCO semantics.
- **Synthetic L2 order book** — uses real provider depth when available,
  with queue-position tracking and Almgren-style market impact.
- **Slippage**, **latency**, and **random-rejection** simulation for
  stress-testing strategy robustness.
- **Mark-to-bid** valuation for realistic unrealized P&L.

**Data** — a pluggable `MarketDataProvider` layer:

- Built-in providers: `yfinance`, `jugaad-data`, `stooq`, `nse-bhavcopy`
  (official EOD), `nsepython`, `alphavantage`, `twelvedata`, `finnhub`,
  plus live broker feeds `upstox`, `dhan` and `kite` (real bid/ask + market
  depth).
- Per-provider **circuit breakers**, **median aggregation** across sources,
  a first-wins `resilient_feed()` helper, and a name registry.
- **Live NSE/BSE holiday calendar** from the exchange-published API, cached
  with an offline fallback. The bundled fallback holds NSE dates only; a
  BSE broker uses them unless you supply BSE holidays.

**Engineering & safety**

- Thread-safe SQLite persistence (WAL, atomic transactions, versioned
  migrations).
- Session-phase awareness (PRE_OPEN / REGULAR / POST_CLOSE / CLOSED).
- Risk controls: kill switch, symbol whitelist, per-order and per-position
  notional caps.
- Idempotency keys, an immutable cash ledger with an invariant check,
  broker fee presets (Zerodha, Upstox, Groww, Angel One, ICICIdirect),
  a symbol master with delisting, corporate actions (splits, bonuses,
  rights and dividends),
  and a persisted event log with an in-process observability bus.
- Multi-account support, an optional CLI, and an optional MCP server so
  LLM agents can trade through tool calls.

## What's new in 0.1.1

A correctness release, with no new features. **Back up your SQLite
database before upgrading**: migrations run when the broker opens it.

- **Upgrades keep your history.** Upgrading an old database no longer
  deletes its trades and idempotency keys. Rows already lost by an
  earlier upgrade cannot be restored; opening such an account logs a
  warning.
- **Order submission is idempotent under concurrency**, and partial
  fills, fees, positions and cash stay consistent when fills overlap.
- **Risk limits, cash and sellable shares are checked again at fill
  time**, per product. Intraday square-off sells only shares bought
  intraday.
- **Price bands and book depth apply to the price that fills.** Orders
  do not fill on a locked market or beyond real provider depth.
- **DAY and AMO orders expire with the session they belong to**, and the
  intraday cutoff is enforced.
- **Flat fees are charged once per order**, and intraday sells pay no DP
  charge.
- **BSE brokers use BSE prices and calendar.** Invalid prices fall
  through to the next provider, and provider outages are no longer read
  as "no data".
- **Symbols are case- and whitespace-insensitive**, including symbols
  stored by earlier versions.

Some behaviour changed on purpose. The ones most likely to affect an
existing strategy:

- A default broker on a feed with no bid or ask now pays the configured
  slippage (5 bps by default). It used to fill at exactly the last price.
- A queued order that fails an account check when it fills is rejected.
  An order with insufficient cash used to stay pending.
- A market-entry bracket that cannot execute raises an error. It used to
  return a rejected parent order.
- An AMO left unfilled expires at the close of its session.

The full list is in the [changelog](CHANGELOG.md).

## Installation & Upgrade

```bash
pip install papertrade-india               # core
pip install 'papertrade-india[jugaad]'     # + NSE-direct fallback data
pip install 'papertrade-india[cli]'        # + Typer/Rich CLI
pip install 'papertrade-india[mcp]'        # + MCP server
pip install 'papertrade-india[dev]'        # + tests and linting
```

Requires Python 3.10+.

To upgrade an existing install:

```bash
pip install --upgrade papertrade-india
python -c "import papertrade_india; print(papertrade_india.__version__)"
```

**Back up your SQLite database before you upgrade.** The broker migrates
the file the first time it opens it with a new version, and a migration
cannot be undone:

```bash
cp data/india_paper.db data/india_paper.db.backup
```

`data/india_paper.db` is the default path; use the `db_path` you passed to
`IndiaPaperBroker` if it differs. If the database is in use, stop the
process first so the copy is complete. Then read the
[changelog](CHANGELOG.md) for behaviour changes before running a strategy
on the new version.

## Quickstart

```python
from papertrade_india import IndiaPaperBroker

broker = IndiaPaperBroker(initial_capital=1_000_000)

# Market buy (inside NSE trading hours)
order = broker.buy("RELIANCE", 10)
print(order.filled_avg_price, order.fees_paid)

# Inspect state
for position in broker.get_positions():
    print(position.symbol, position.qty, position.unrealized_pl)

account = broker.get_account()
print(f"Equity: ₹{account.equity:,.2f}  Cash: ₹{account.cash:,.2f}")

# Realize P&L. Under the default T+1 settlement, delivery shares can be
# sold from the next trading day.
broker.sell("RELIANCE", 10)
```

For a same-day round trip, trade the intraday product:

```python
from papertrade_india import ProductType

broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
broker.sell("RELIANCE", 10, product_type=ProductType.INTRADAY)
```

The full getting-started walkthrough and a worked example for **every**
feature — limit orders, multiple accounts, risk controls, live data feeds,
realism configuration, and more — live in **[QUICKSTART.md](QUICKSTART.md)**.
Runnable scripts are in [`examples/`](examples/).

## Configuration

Most providers and live broker feeds need an API key or token. Everything
is optional — with no keys set, the broker uses the free
`yfinance → jugaad-data` fallback chain and works out of the box. There
are three ways to supply credentials:

**1. Pass them directly to the provider** (most explicit — no env needed):

```python
from papertrade_india import IndiaPaperBroker, resilient_feed
from papertrade_india.providers import UpstoxProvider, UpstoxInstrumentMaster

feed = resilient_feed([
    UpstoxProvider(access_token="your-token", resolve=UpstoxInstrumentMaster().resolve),
])
broker = IndiaPaperBroker(price_feed=feed)
```

Every provider accepts its key this way: `FinnhubProvider(api_key=...)`,
`DhanProvider(client_id=..., access_token=...)`,
`KiteProvider(api_key=..., access_token=...)`, and so on.

**2. Set an environment variable** — every provider falls back to it:

```bash
export UPSTOX_ACCESS_TOKEN="your-token"
python your_script.py
```

The variable names are listed in [`.env.example`](.env.example) (e.g.
`UPSTOX_ACCESS_TOKEN`, `FINNHUB_API_KEY`, `ALPHA_VANTAGE_API_KEY`,
`DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN`).

**3. Use a `.env` file** — copy [`.env.example`](.env.example) to `.env`
in the folder you run from and fill in your keys. That's all: the library
reads it when it is imported, so there is no code to add.

```bash
cp .env.example .env      # then edit .env
python your_script.py
```

Only the variables listed in `.env.example` are read; anything else in the
file is ignored. A variable already set in your shell wins over the file.
Set `PAPERTRADE_INDIA_NO_DOTENV=1` to turn this off.

## Fee model

Defaults match a typical discount-broker delivery account:

| Component | Default rate | Applies to |
|:---|:---|:---|
| Brokerage | ₹0 | Both sides (delivery) |
| STT | 0.1% | Both sides |
| Exchange charge | 0.00322% (NSE) / 0.00375% (BSE) | Both sides |
| GST | 18% on (brokerage + exchange) | Both sides |
| SEBI charges | ₹10 per crore | Both sides |
| Stamp duty | 0.015% | Buy only |
| DP charge | ₹13.5 | Delivery sells, once per order |

Flat components (the DP charge, a flat brokerage and the brokerage cap)
are charged once per order, however many partial fills it has. Intraday
sells pay no DP charge. Override any field via `FeeConfig`, or use a named
preset, to model intraday or full-service brokers. Formulas are in
[docs/FEES.md](docs/FEES.md).

## Scope & limitations

The simulator is intentionally focused on **cash equity, delivery,
long-only** trading. It is a faithful behavioral simulator, not an exchange
replica:

| Limitation | Notes |
|:---|:---|
| Synthetic order book, not a real matching engine | Uses real provider depth when available; accurate for retail order sizes. True queue priority isn't reproducible from retail data. |
| Snapshot prices, not a tick stream | Fills price off the latest snapshot — negligible at daily/swing cadence. |
| Corporate actions applied manually | Via `apply_split`, `apply_bonus`, `apply_rights` and `apply_dividend`. Resting orders are not adjusted by a split or bonus. |
| Market orders fill in full or not at all | A market order that real provider depth cannot supply is declined; there are no partial market fills. |
| BSE holidays are not bundled | Supply them, or use the live holiday provider. |
| No margin, leverage, or short selling | Cash, long-only by design. |
| No options or F&O | Equity only. |

Release history and behaviour changes are in the [changelog](CHANGELOG.md).

## Contributing

Issues and pull requests are welcome. Install the dev extras and run the
test suite before submitting:

```bash
pip install -e '.[dev]'
pytest
ruff check src tests examples
```

## License

[MIT](LICENSE) — use it however you want.

## Disclaimer

This is a **simulated** broker; it does not place real trades. It is not
investment advice. Always verify calculations against your actual broker's
contract notes before relying on the simulator's outputs for tax,
compliance, or investment decisions.
