"""Unit tests for the circuit-breaker provider wrapper."""

from __future__ import annotations

import time
from datetime import date, datetime

import pytest

from papertrade_india.providers import (
    OHLCV,
    CircuitBreakerProvider,
    CircuitOpenError,
    CompositeProvider,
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


def _drive(p: CircuitBreakerProvider, inner: _Toggle, fail: bool) -> None:
    """One call through the breaker; a failing call must raise."""
    inner.fail = fail
    if fail:
        with pytest.raises(ProviderError):
            p.get_quote("X")
    else:
        assert p.get_quote("X") is not None


def test_breaker_starts_closed() -> None:
    p = CircuitBreakerProvider(_Toggle())
    assert not p.health.is_open
    assert p.get_quote("X") is not None


def test_breaker_opens_after_threshold_failures() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=3, open_seconds=10.0)
    for _ in range(3):
        _drive(p, inner, fail=True)
    assert p.health.is_open
    # Subsequent call should fast-fail without touching inner, and say why.
    inner.calls = 0
    with pytest.raises(CircuitOpenError, match="open"):
        p.get_quote("X")
    assert inner.calls == 0  # short-circuited


def test_failed_call_reraises_provider_error_after_counting() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=5)
    inner.fail = True
    with pytest.raises(ProviderError, match="boom") as exc_info:
        p.get_quote("X")
    # A real failure is not reported as an open breaker.
    assert not isinstance(exc_info.value, CircuitOpenError)
    assert p.health.total_failures == 1


def test_open_breaker_refusal_is_not_counted_as_failure() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=2, open_seconds=10.0)
    _drive(p, inner, fail=True)
    _drive(p, inner, fail=True)
    assert p.health.is_open
    for _ in range(3):
        with pytest.raises(CircuitOpenError):
            p.get_quote("X")
    assert p.health.total_failures == 2
    assert p.health.total_calls == 2


def test_breaker_recovers_via_half_open_probe() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner,
        failure_threshold=2,
        open_seconds=0.05,  # very short for the test
    )
    _drive(p, inner, fail=True)
    _drive(p, inner, fail=True)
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
    # Any exception from the inner provider is counted and surfaced as a
    # ProviderError, with the original kept as the cause.
    for _ in range(2):
        with pytest.raises(ProviderError) as exc_info:
            p.get_quote("X")
        assert isinstance(exc_info.value.__cause__, RuntimeError)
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
    _drive(p, inner, fail=True)
    _drive(p, inner, fail=True)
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
    inner = _Toggle()
    p = _open_then_go_empty(inner)
    # _Toggle inherits the base get_history, which returns [].
    assert p.get_history("X", date(2026, 1, 1), date(2026, 1, 2)) == []
    assert p.health.state == "closed"


def test_health_failure_rate_tracks_window() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, window_size=10, failure_threshold=100)
    for _ in range(7):
        _drive(p, inner, fail=False)
    for _ in range(3):
        _drive(p, inner, fail=True)
    # 3 failures out of 10 = 0.3
    assert p.health.failure_rate == 0.3


def test_single_failure_does_not_open_fresh_breaker() -> None:
    # Regression: one failure out of one call is a 100% failure rate, so a
    # fresh breaker used to open on its first error whatever
    # failure_threshold said.
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=3, open_seconds=10.0)
    _drive(p, inner, fail=True)
    assert p.health.state == "closed"
    _drive(p, inner, fail=True)
    assert p.health.state == "closed"
    # Still closed, so the inner provider is still being asked.
    assert inner.calls == 2
    _drive(p, inner, fail=True)
    assert p.health.is_open  # the third consecutive failure opens it


def test_rate_rule_waits_for_minimum_sample() -> None:
    # fail/ok/fail never reaches two consecutive failures; with only three
    # calls in the window the rate rule must not open it either.
    inner = _Toggle()
    p = CircuitBreakerProvider(
        inner, failure_threshold=2, min_calls=6, open_seconds=10.0,
    )
    for fail in (True, False, True):
        _drive(p, inner, fail)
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
        _drive(p, inner, fail)
    assert p.health.state == "closed"  # four calls: below the sample
    _drive(p, inner, fail=True)  # fifth call: 3/5 failures > 50%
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
        _drive(p, inner, fail)
    assert p.health.is_open


def test_failed_half_open_probe_reopens() -> None:
    inner = _Toggle()
    p = _open_then_go_empty(inner)
    _drive(p, inner, fail=True)  # the probe fails
    assert p.health.state == "open"


def test_reset_recovers_state() -> None:
    inner = _Toggle()
    p = CircuitBreakerProvider(inner, failure_threshold=2)
    _drive(p, inner, fail=True)
    _drive(p, inner, fail=True)
    assert p.health.is_open
    p.reset()
    assert not p.health.is_open
    assert p.health.consecutive_failures == 0


# ── History follows the same contract ─────────────────────────────


_BAR = OHLCV(
    timestamp=datetime(2026, 5, 18), open=1.0, high=2.0, low=0.5,
    close=1.5, volume=10,
)


class _HistoryToggle(_Toggle):
    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="hist-toggle",
            description="test stub",
            capabilities=ProviderCapability.LAST_PRICE | ProviderCapability.OHLCV_DAILY,
        )

    def get_history(self, symbol, start, end, interval="1d"):  # type: ignore[override]
        self.calls += 1
        if self.fail:
            raise self.exception_class("history down")
        return [_BAR]


def test_history_outage_raises_instead_of_empty_list() -> None:
    inner = _HistoryToggle()
    inner.exception_class = RuntimeError
    p = CircuitBreakerProvider(inner, failure_threshold=2, open_seconds=10.0)
    inner.fail = True
    with pytest.raises(ProviderError, match="history down"):
        p.get_history("X", date(2026, 5, 18), date(2026, 5, 18))
    assert p.health.total_failures == 1
    with pytest.raises(ProviderError):
        p.get_history("X", date(2026, 5, 18), date(2026, 5, 18))
    assert p.health.is_open
    with pytest.raises(CircuitOpenError):
        p.get_history("X", date(2026, 5, 18), date(2026, 5, 18))


def test_history_success_passes_through() -> None:
    p = CircuitBreakerProvider(_HistoryToggle())
    assert p.get_history("X", date(2026, 5, 18), date(2026, 5, 18)) == [_BAR]


# ── A composite over breakers can now tell an outage from "no data" ──


def test_composite_of_failing_breakers_raises() -> None:
    a, b = _Toggle(), _Toggle()
    a.fail = b.fail = True
    comp = CompositeProvider([CircuitBreakerProvider(a), CircuitBreakerProvider(b)])
    with pytest.raises(ProviderError):
        comp.get_quote("X")


def test_composite_of_open_breakers_raises() -> None:
    a = _Toggle()
    breaker = CircuitBreakerProvider(a, failure_threshold=1, open_seconds=10.0)
    _drive(breaker, a, fail=True)
    assert breaker.health.is_open
    comp = CompositeProvider([breaker])
    with pytest.raises(CircuitOpenError):
        comp.get_quote("X")


def test_composite_falls_through_open_breaker_to_healthy_child() -> None:
    bad, good = _Toggle(), _Toggle()
    breaker = CircuitBreakerProvider(bad, failure_threshold=1, open_seconds=10.0)
    _drive(breaker, bad, fail=True)
    comp = CompositeProvider([breaker, CircuitBreakerProvider(good)])
    q = comp.get_quote("X")
    assert q is not None
    assert q.last == 100.0


def test_composite_history_outage_over_breakers_raises() -> None:
    inner = _HistoryToggle()
    inner.fail = True
    comp = CompositeProvider([CircuitBreakerProvider(inner)])
    with pytest.raises(ProviderError):
        comp.get_history("X", date(2026, 5, 18), date(2026, 5, 18))


def test_composite_of_empty_breakers_still_answers_empty() -> None:
    inner = _Toggle()
    inner.get_quote = lambda symbol: None  # type: ignore[assignment]
    comp = CompositeProvider([CircuitBreakerProvider(inner)])
    assert comp.get_quote("NOSUCH") is None
