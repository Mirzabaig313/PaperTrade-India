"""Idempotency-key tracking.

Backend convention (per the global steering rules): mutating operations
should accept an idempotency key, replay the same response on repeat
delivery, and reject mismatched parameters under the same key.

Storage model
-------------
Per (account_id, key) we store:

- The originating order id (so replays return the same ``Order``).
- A stable hash of the request parameters (so we can detect mismatched
  replays — that's a client bug we want to surface, not silently allow).
- A creation timestamp; rows are pruned by ``cleanup_expired`` per a TTL
  (default 24h, matching common backend conventions).

Key scope is per-account to prevent cross-client collisions. Same key
across two different accounts is allowed.

Atomicity
---------
The key is claimed inside the same ``BEGIN IMMEDIATE`` transaction that
writes the order row (see :class:`Claim`). Two concurrent submissions
with one key therefore serialize on the write lock: the first commits
order + key together, the second finds the key already present, rolls
back its own writes and replays the first order. A check-then-execute-
then-store sequence across separate transactions let both fill.

Fingerprint versions
--------------------
``request_hash`` values written by :func:`fingerprint` carry a ``v2:``
prefix and cover every parameter that changes execution (side, symbol,
qty, order type, limit / stop / target price, time-in-force, product
type, exchange). Rows written by older versions hold an unprefixed
:func:`hash_request` digest that covers only the first six of those.
:func:`request_matches` compares such legacy rows against the legacy
digest, so an identical replay still returns the stored order (it
cannot tell product / stop / target apart, exactly as before) until the
row ages out under :func:`cleanup_expired`. No schema change.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from .market_hours import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    account_id TEXT NOT NULL,
    key TEXT NOT NULL,
    -- SHA-256 hex of canonical request params, so a replay with
    -- different params raises IdempotencyConflict instead of silently
    -- returning the first response.
    request_hash TEXT NOT NULL,
    order_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_id, key),
    FOREIGN KEY (account_id) REFERENCES account(account_id) ON DELETE CASCADE,
    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created
    ON idempotency_keys(created_at);
"""


@dataclass(frozen=True)
class IdempotencyEntry:
    account_id: str
    key: str
    request_hash: str
    order_id: str
    created_at: datetime


class KeyAlreadyClaimed(Exception):  # noqa: N818 — internal control flow
    """Internal: another submission committed this key first.

    Raised by :meth:`Claim.check` inside the caller's write transaction
    so the transaction rolls back before anything is written. The order
    pipeline catches it and replays the stored order; it never reaches
    a broker caller.
    """

    def __init__(self, entry: IdempotencyEntry) -> None:
        super().__init__(f"idempotency key {entry.key!r} already claimed")
        self.entry = entry


_FINGERPRINT_PREFIX = "v2:"


def _fmt_price(p: float | None) -> str:
    return f"{p:.10g}" if p is not None else "-"


@dataclass(frozen=True)
class RequestParams:
    """Every order parameter that changes execution, for fingerprinting.

    Pass the already normalized symbol so ``reliance`` and ``RELIANCE``
    replay alike. Enum-valued fields are passed as their ``.value``.
    """

    side: str
    symbol: str
    qty: float
    order_type: str
    limit_price: float | None
    time_in_force: str
    product_type: str
    stop_price: float | None
    target_price: float | None
    exchange: str


def fingerprint(params: RequestParams) -> str:
    """Versioned hash over every field of ``params``.

    Same float formatting as :func:`hash_request`, so trivial
    representation drift (``2500.0`` vs ``2500``) is not a conflict.
    """
    parts = (
        params.side,
        params.symbol,
        f"{params.qty:.10g}",
        params.order_type,
        _fmt_price(params.limit_price),
        params.time_in_force,
        params.product_type,
        _fmt_price(params.stop_price),
        _fmt_price(params.target_price),
        params.exchange,
    )
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()
    return _FINGERPRINT_PREFIX + digest


def request_matches(stored_hash: str, params: RequestParams) -> bool:
    """True when ``stored_hash`` was produced by the same request.

    A legacy (unprefixed) hash is compared against :func:`hash_request`
    over the six fields it covered, so pre-upgrade keys keep replaying.
    """
    if stored_hash.startswith(_FINGERPRINT_PREFIX):
        return stored_hash == fingerprint(params)
    return stored_hash == hash_request(
        side=params.side, symbol=params.symbol, qty=params.qty,
        order_type=params.order_type, limit_price=params.limit_price,
        time_in_force=params.time_in_force,
    )


def hash_request(side: str, symbol: str, qty: float,
                 order_type: str, limit_price: float | None,
                 time_in_force: str) -> str:
    """Legacy (unversioned) hash of the request parameters.

    Kept so rows written before :func:`fingerprint` existed can still
    be matched; new rows are written with :func:`fingerprint`.

    Order matters and floats are formatted to a fixed precision so trivial
    representation drift (e.g. ``2500.0`` vs ``2500``) doesn't cause
    spurious conflicts.
    """
    parts = (
        side,
        symbol,
        f"{qty:.10g}",
        order_type,
        f"{limit_price:.10g}" if limit_price is not None else "-",
        time_in_force,
    )
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def lookup(
    conn: sqlite3.Connection,
    account_id: str,
    key: str,
) -> IdempotencyEntry | None:
    row = conn.execute(
        "SELECT account_id, key, request_hash, order_id, created_at "
        "FROM idempotency_keys WHERE account_id = ? AND key = ?",
        (account_id, key),
    ).fetchone()
    if row is None:
        return None
    return IdempotencyEntry(
        account_id=row["account_id"],
        key=row["key"],
        request_hash=row["request_hash"],
        order_id=row["order_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def store(
    conn: sqlite3.Connection,
    account_id: str,
    key: str,
    request_hash: str,
    order_id: str,
    now_iso: str,
) -> None:
    conn.execute(
        "INSERT INTO idempotency_keys "
        "(account_id, key, request_hash, order_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (account_id, key, request_hash, order_id, now_iso),
    )


@dataclass(frozen=True)
class Claim:
    """An idempotency key to claim inside an order-writing transaction.

    Usage, inside ``with persistence.transaction() as conn``:

    - :meth:`check` as the first statement, before any cash, position
      or event write, so a duplicate aborts without side effects;
    - :meth:`take` right after the order row is inserted (the key row
      has a foreign key on ``orders.id``).

    Both raise :class:`KeyAlreadyClaimed` when the key is already
    committed, which rolls the whole transaction back.
    """

    account_id: str
    key: str
    request_hash: str
    created_at: str

    def check(self, conn: sqlite3.Connection) -> None:
        entry = lookup(conn, self.account_id, self.key)
        if entry is not None:
            raise KeyAlreadyClaimed(entry)

    def take(self, conn: sqlite3.Connection, order_id: str) -> None:
        self.check(conn)
        store(conn, self.account_id, self.key, self.request_hash, order_id,
              self.created_at)


def cleanup_expired(
    conn: sqlite3.Connection,
    ttl: timedelta = timedelta(hours=24),
    now: datetime | None = None,
) -> int:
    """Delete idempotency rows older than ``ttl``. Returns count deleted.

    Idempotency keys past their TTL are no longer protected — a replay
    with the same key will be treated as a fresh request. Backend
    convention is 24–48h; we default to 24h.
    """
    now = now or datetime.now(IST)
    cutoff = (now - ttl).isoformat()
    cur = conn.execute(
        "DELETE FROM idempotency_keys WHERE created_at < ?",
        (cutoff,),
    )
    return cur.rowcount
