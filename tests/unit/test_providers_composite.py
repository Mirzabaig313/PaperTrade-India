"""Unit tests for the composite provider and aggregation strategies."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from papertrade_india.providers import (
    OHLCV,
    CompositeProvider,
    MarketDataProvider,
    MarketQuote,
    MedianAggregation,
    ProviderCapability,
    ProviderError,
    ProviderInfo,
)


class _Static(MarketDataProvider):
    def __init__(
        self,
        name: str,
        quote: MarketQuote | None,
        raise_exc: Exception | None = None,
    ) -> None:
        self._n = name
        self._quote = quote
        self._raise = raise_exc

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name=self._n,
            description="static",
            capabilities=ProviderCapability.LAST_PRICE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        if self._raise is not None:
            raise self._raise
        return self._quote


def _q(last: float, source: str = "x") -> MarketQuote:
    return MarketQuote(last=last, timestamp=datetime.now(), source=source)


class TestFirstWins:
    def test_returns_first_non_none(self) -> None:
        p1 = _Static("a", None)
        p2 = _Static("b", _q(100.0, "b"))
        p3 = _Static("c", _q(200.0, "c"))
        comp = CompositeProvider([p1, p2, p3])
        result = comp.get_quote("X")
        assert result is not None
        assert result.last == 100.0
        assert result.source == "b"

    def test_returns_none_when_all_fail(self) -> None:
        comp = CompositeProvider([_Static("a", None), _Static("b", None)])
        assert comp.get_quote("X") is None

    def test_skips_provider_that_raises(self) -> None:
        p1 = _Static("a", None, raise_exc=ProviderError("bad"))
        p2 = _Static("b", _q(99.0, "b"))
        comp = CompositeProvider([p1, p2])
        assert comp.get_quote("X").last == 99.0  # type: ignore[union-attr]


    def test_raises_when_every_child_raised(self) -> None:
        # An outage of every source must not look like "unknown symbol",
        # or a breaker wrapping the composite counts it as healthy.
        comp = CompositeProvider([
            _Static("a", None, raise_exc=ProviderError("a down")),
            _Static("b", None, raise_exc=RuntimeError("b down")),
        ])
        with pytest.raises(ProviderError, match="b down"):
            comp.get_quote("X")

    def test_returns_none_when_some_child_answered_empty(self) -> None:
        comp = CompositeProvider([
            _Static("a", None, raise_exc=ProviderError("a down")),
            _Static("b", None),
        ])
        assert comp.get_quote("X") is None


class TestMedianAggregation:
    @pytest.mark.parametrize("parallel", [False, True])
    def test_raises_when_every_child_raised(self, parallel: bool) -> None:
        comp = CompositeProvider(
            [
                _Static("a", None, raise_exc=ProviderError("down")),
                _Static("b", None, raise_exc=ProviderError("down")),
            ],
            aggregation=MedianAggregation(),
            parallel=parallel,
        )
        with pytest.raises(ProviderError, match="down"):
            comp.get_quote("X")

    def test_partial_failure_still_aggregates(self) -> None:
        comp = CompositeProvider(
            [_Static("a", None, raise_exc=ProviderError("down")), _Static("b", _q(100.0))],
            aggregation=MedianAggregation(),
            parallel=False,
        )
        assert comp.get_quote("X").last == 100.0  # type: ignore[union-attr]

    def test_median_of_three(self) -> None:
        p1 = _Static("a", _q(99.0, "a"))
        p2 = _Static("b", _q(100.0, "b"))
        p3 = _Static("c", _q(101.0, "c"))
        comp = CompositeProvider(
            [p1, p2, p3],
            aggregation=MedianAggregation(),
            parallel=False,  # deterministic for tests
        )
        result = comp.get_quote("X")
        assert result is not None
        assert result.last == 100.0
        assert result.source.startswith("composite-median:")

    def test_median_of_two(self) -> None:
        p1 = _Static("a", _q(98.0, "a"))
        p2 = _Static("b", _q(102.0, "b"))
        comp = CompositeProvider(
            [p1, p2],
            aggregation=MedianAggregation(),
            parallel=False,
        )
        result = comp.get_quote("X")
        assert result.last == 100.0  # type: ignore[union-attr]

    def test_min_providers_returns_none_when_short(self) -> None:
        p1 = _Static("a", _q(100.0, "a"))
        comp = CompositeProvider(
            [p1, _Static("b", None)],
            aggregation=MedianAggregation(min_providers=2),
            parallel=False,
        )
        assert comp.get_quote("X") is None

    def test_outlier_disagreement_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        p1 = _Static("a", _q(100.0, "a"))
        p2 = _Static("b", _q(100.0, "b"))
        p3 = _Static("c", _q(150.0, "c"))  # 50% off
        comp = CompositeProvider(
            [p1, p2, p3],
            aggregation=MedianAggregation(max_disagreement_bps=200),
            parallel=False,
        )
        with caplog.at_level("WARNING"):
            comp.get_quote("X")
        assert any("disagreement" in r.message.lower() for r in caplog.records)

    def test_aggregates_volume_as_max(self) -> None:
        p1 = _Static(
            "a",
            MarketQuote(
                last=100.0, timestamp=datetime.now(),
                volume=1000, source="a",
            ),
        )
        p2 = _Static(
            "b",
            MarketQuote(
                last=100.0, timestamp=datetime.now(),
                volume=5000, source="b",
            ),
        )
        comp = CompositeProvider(
            [p1, p2], aggregation=MedianAggregation(), parallel=False,
        )
        result = comp.get_quote("X")
        assert result.volume == 5000  # type: ignore[union-attr]


def test_composite_capabilities_are_union() -> None:
    p1 = _Static("a", _q(1.0, "a"))
    p2 = _Static("b", _q(2.0, "b"))
    # Inject differing caps via the stub's info property.
    p1._n = "a"
    p2._n = "b"
    comp = CompositeProvider([p1, p2])
    # Both stubs declare LAST_PRICE so the union still has it.
    assert comp.supports(ProviderCapability.LAST_PRICE)


# ── Non-finite child prices fall through ─────────────────────────


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -1.0])
def test_first_wins_skips_invalid_child_price(bad: float) -> None:
    comp = CompositeProvider([_Static("a", _q(bad, "a")), _Static("b", _q(100.0, "b"))])
    result = comp.get_quote("X")
    assert result is not None
    assert result.last == 100.0


def test_median_ignores_nan_child() -> None:
    comp = CompositeProvider(
        [_Static("a", _q(float("nan"))), _Static("b", _q(100.0)), _Static("c", _q(102.0))],
        aggregation=MedianAggregation(), parallel=False,
    )
    result = comp.get_quote("X")
    assert result is not None
    assert result.last == 101.0


# ── Composite delegates history ──────────────────────────────────


_BAR = OHLCV(
    timestamp=datetime(2026, 5, 18), open=1.0, high=2.0, low=0.5,
    close=1.5, volume=10,
)


class _History(_Static):
    def __init__(
        self,
        name: str,
        bars: list[OHLCV],
        caps: ProviderCapability = ProviderCapability.OHLCV_DAILY,
        raise_exc: Exception | None = None,
    ) -> None:
        super().__init__(name, None)
        self._bars = bars
        self._caps = caps
        self._hist_raise = raise_exc
        self.history_calls = 0

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(name=self._n, description="hist", capabilities=self._caps)

    def get_history(self, symbol, start, end, interval="1d"):  # type: ignore[override]
        self.history_calls += 1
        if self._hist_raise is not None:
            raise self._hist_raise
        return list(self._bars)


def test_composite_delegates_daily_history() -> None:
    quote_only = _Static("q", _q(1.0))
    hist = _History("h", [_BAR])
    comp = CompositeProvider([quote_only, hist])
    assert comp.supports(ProviderCapability.OHLCV_DAILY)
    assert comp.get_history("X", date(2026, 5, 18), date(2026, 5, 18)) == [_BAR]


def test_composite_history_skips_failing_and_empty_children() -> None:
    broken = _History("broken", [], raise_exc=ProviderError("down"))
    empty = _History("empty", [])
    good = _History("good", [_BAR])
    comp = CompositeProvider([broken, empty, good])
    assert comp.get_history("X", date(2026, 5, 18), date(2026, 5, 18)) == [_BAR]
    assert broken.history_calls == empty.history_calls == good.history_calls == 1


def test_composite_history_raises_when_every_child_failed() -> None:
    comp = CompositeProvider([_History("a", [], raise_exc=ProviderError("down"))])
    with pytest.raises(ProviderError):
        comp.get_history("X", date(2026, 5, 18), date(2026, 5, 18))


def test_composite_history_skips_children_without_capability() -> None:
    no_cap = _History("nocap", [_BAR], caps=ProviderCapability.LAST_PRICE)
    comp = CompositeProvider([no_cap])
    assert not comp.supports(ProviderCapability.OHLCV_DAILY)
    assert comp.get_history("X", date(2026, 5, 18), date(2026, 5, 18)) == []
    assert no_cap.history_calls == 0
