"""Unit tests for the circuit-breaker provider wrapper."""

from __future__ import annotations

import time
from datetime import datetime

from papertrade_india.providers import (
    CircuitBreakerProvider,
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderError,
    ProviderInfo,
)


class _Toggle(MarketDataProvider):
    """Provider that fails or succeeds on demand."""

    def __init__(self) -> None:
        self.fail = False
        self.calls = 0
        self.exception_class: type[BaseException] = ProviderError

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="toggle",
            description="test stub",
            capabilities=ProviderCapability.LAST_PRICE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        self.calls += 1
        if self.fail:
            raise self.exception_class("boom")
        return MarketQuote(
            last=100.0, timestamp=datetime.now(), source="toggle",
        )


def test_breaker_starts_closed() -> None:
    p = CircuitBreakerProvider(_Toggle())
    assert not p.health.is_open
    assert p.get_quote("X") is not None


def test_breaker_opens_after_threshold_failures() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=3, open_seconds=10.0)
    inner.fail = True
    for _ in range(3):
        assert p.get_quote("X") is None
    assert p.health.is_open
    # Subsequent call should fast-fail without touching inner.
    inner.calls = 0
    assert p.get_quote("X") is None
    assert inner.calls == 0  # short-circuited


def test_breaker_recovers_via_half_open_probe() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner,
        failure_threshold=2,
        open_seconds=0.05,  # very short for the test
    )
    inner.fail = True
    p.get_quote("X")
    p.get_quote("X")
    assert p.health.is_open

    # Wait until OPEN window elapses.
    time.sleep(0.06)
    inner.fail = False
    quote = p.get_quote("X")  # probe attempt
    assert quote is not None
    assert not p.health.is_open  # back to CLOSED


def test_breaker_handles_unexpected_exception_types() -> None:
    inner = _Toggle()
    inner.exception_class = RuntimeError
    p = CircuitBreakerProvider(inner, failure_threshold=2)
    inner.fail = True
    # The breaker swallows unexpected exceptions too — it's a wrapper,
    # not a re-raiser. Returning None is the contract.
    assert p.get_quote("X") is None
    assert p.get_quote("X") is None
    assert p.health.is_open


def test_unknown_symbol_does_not_open_breaker() -> None:
    inner = _Toggle()
    # Override to always return None (== "unknown symbol")
    inner.get_quote = lambda symbol: None  # type: ignore[assignment]
    p = CircuitBreakerProvider(inner, failure_threshold=2)
    for _ in range(5):
        assert p.get_quote("UNKNOWN") is None
    assert not p.health.is_open  # None ≠ failure


def _open_then_go_empty(inner: _Toggle) -> CircuitBreakerProvider:
    """Open the breaker, then make the inner provider answer "empty"."""
    # open_seconds=0 → the very next call is the half-open probe (no sleep).
    p = CircuitBreakerProvider(inner, failure_threshold=2, open_seconds=0.0)
    inner.fail = True
    p.get_quote("X")
    p.get_quote("X")
    assert p.health.state == "open"
    inner.fail = False
    return p


def test_half_open_probe_with_no_quote_closes_breaker() -> None:
    # Regression: an empty-but-healthy probe left the breaker stuck
    # in HALF_OPEN, refusing every later call forever.
    inner = _Toggle()
    p = _open_then_go_empty(inner)
    inner.get_quote = lambda symbol: None  # type: ignore[assignment]
    assert p.get_quote("NOSUCH") is None  # the probe
    # `is_open` is False in HALF_OPEN too, so check the state itself.
    assert p.health.state == "closed"
    # And the next call actually reaches the inner provider.
    calls = {"n": 0}

    def _count(symbol: str) -> MarketQuote | None:
        calls["n"] += 1
        return None

    inner.get_quote = _count  # type: ignore[assignment]
    p.get_quote("NOSUCH")
    assert calls["n"] == 1


def test_half_open_probe_with_empty_history_closes_breaker() -> None:
    from datetime import date

    inner = _Toggle()
    p = _open_then_go_empty(inner)
    # _Toggle inherits the base get_history, which returns [].
    assert p.get_history("X", date(2026, 1, 1), date(2026, 1, 2)) == []
    assert p.health.state == "closed"


def test_health_failure_rate_tracks_window() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, window_size=10, failure_threshold=100)
    inner.fail = False
    for _ in range(7):
        p.get_quote("X")
    inner.fail = True
    for _ in range(3):
        p.get_quote("X")
    # 3 failures out of 10 = 0.3
    assert p.health.failure_rate == 0.3


def test_single_failure_does_not_open_fresh_breaker() -> None:
    # Regression: one failure out of one call is a 100% failure rate, so a
    # fresh breaker used to open on its first error whatever
    # failure_threshold said.
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=3, open_seconds=10.0)
    inner.fail = True
    assert p.get_quote("X") is None
    assert p.health.state == "closed"
    assert p.get_quote("X") is None
    assert p.health.state == "closed"
    # Still closed, so the inner provider is still being asked.
    assert inner.calls == 2
    assert p.get_quote("X") is None
    assert p.health.is_open  # the third consecutive failure opens it


def test_rate_rule_waits_for_minimum_sample() -> None:
    # fail/ok/fail never reaches two consecutive failures; with only three
    # calls in the window the rate rule must not open it either.
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner, failure_threshold=2, min_calls=6, open_seconds=10.0,
    )
    for fail in (True, False, True):
        inner.fail = fail
        p.get_quote("X")
    assert p.health.failure_rate > 0.5
    assert p.health.state == "closed"


def test_rate_rule_opens_once_minimum_sample_is_met() -> None:
    # The same alternating pattern, continued to the minimum sample with
    # more failures than successes, opens on the rate rule alone.
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner, failure_threshold=100, min_calls=5, open_seconds=10.0,
    )
    for fail in (True, False, True, False):
        inner.fail = fail
        p.get_quote("X")
    assert p.health.state == "closed"  # four calls: below the sample
    inner.fail = True
    p.get_quote("X")  # fifth call: 3/5 failures > 50%
    assert p.health.is_open


def test_min_calls_is_capped_at_window_size() -> None:
    # A minimum sample larger than the window would disable the rate rule
    # for good; it is capped at the window size instead.
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner, failure_threshold=100, window_size=4, min_calls=50,
        open_seconds=10.0,
    )
    for fail in (True, False, True, True):
        inner.fail = fail
        p.get_quote("X")
    assert p.health.is_open


def test_failed_half_open_probe_reopens() -> None:
    inner = _Toggle()
    p = _open_then_go_empty(inner)
    inner.fail = True
    assert p.get_quote("X") is None  # the probe fails
    assert p.health.state == "open"


def test_reset_recovers_state() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=2)
    inner.fail = True
    p.get_quote("X")
    p.get_quote("X")
    assert p.health.is_open
    p.reset()
    assert not p.health.is_open
    assert p.health.consecutive_failures == 0
