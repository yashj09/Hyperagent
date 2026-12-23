"""LiquidationAggregator + parked cascade strategy, against a fake source."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from hyperagent import config
from hyperagent.core import liquidation_aggregator as la
from hyperagent.core.liquidation_aggregator import LiquidationAggregator, LiquidationEvent
from hyperagent.core.state import AgentState
from hyperagent.strategies.liquidation_cascade_v2 import LiquidationCascadeV2Strategy

MIN = 60_000
NOW = 1_798_020_000_000


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": NOW}
    monkeypatch.setattr(la.time, "time", lambda: now["ms"] / 1000)
    return now


class FakeSource:
    """Honours the LiquidationSource contract; newest first like real feeds."""

    def __init__(self, clock):
        self.clock, self.events, self.calls, self.fail = clock, [], [], False

    def add(self, minutes_ago, usd=50_000, side="Long", coin="SOL"):
        self.events.append(LiquidationEvent(coin, self.clock["ms"] - minutes_ago * MIN, usd, side))

    async def get_recent_liquidations(self, *, min_notional_usd, limit, start_time_ms):
        self.calls.append((start_time_ms, limit))
        if self.fail:
            raise RuntimeError("down")
        # A None start (old first poll) means "no lower bound".
        out = [e for e in self.events if start_time_ms is None or e.time_ms >= start_time_ms]
        return sorted(out, key=lambda e: -e.time_ms)[:limit]


def poll(agg):
    return asyncio.run(agg.poll(["SOL"]))["SOL"]


def test_first_poll_counts_only_the_window(clock):
    src = FakeSource(clock)
    for m in (5, 50, 90, 120, 179):
        src.add(m)
    s = poll(LiquidationAggregator(src))
    assert (s.hour_event_count, s.hour_long_usd) == (2, 100_000)
    assert src.calls[0][0] == NOW - 60 * MIN


def test_events_expire_and_overlap_is_not_double_counted(clock):
    src = FakeSource(clock)
    src.add(50)
    src.add(0)  # exactly on the poll boundary
    agg = LiquidationAggregator(src)
    assert poll(agg).hour_event_count == 2
    clock["ms"] += 30_000
    assert poll(agg).hour_event_count == 2
    clock["ms"] += 15 * MIN
    assert poll(agg).hour_event_count == 1


def test_late_indexed_event_is_picked_up(clock):
    src = FakeSource(clock)
    agg = LiquidationAggregator(src)
    poll(agg)
    src.add(1)  # happened before the first poll, published after it
    clock["ms"] += 30_000
    assert poll(agg).hour_event_count == 1


def test_failed_poll_loses_nothing(clock):
    src = FakeSource(clock)
    agg = LiquidationAggregator(src)
    poll(agg)
    clock["ms"] += 10 * MIN
    src.add(6)
    src.fail = True
    with pytest.raises(RuntimeError):
        poll(agg)
    src.fail = False
    clock["ms"] += 10 * MIN
    assert poll(agg).hour_event_count == 1


def test_truncated_response_is_completed_or_refused(clock, monkeypatch):
    monkeypatch.setattr(config, "CASCADE_V2_FETCH_LIMIT", 10)
    src = FakeSource(clock)
    for i in range(35):
        src.add(1 + i, side="Short" if i > 20 else "Long")
    s = poll(LiquidationAggregator(src))
    assert (s.hour_event_count, s.hour_short_usd) == (35, 14 * 50_000)
    monkeypatch.setattr(config, "CASCADE_V2_FETCH_LIMIT", 1)
    with pytest.raises(RuntimeError, match="truncated"):
        poll(LiquidationAggregator(src))


def test_widened_window_is_backfilled(clock, monkeypatch):
    src = FakeSource(clock)
    src.add(90)
    agg = LiquidationAggregator(src)
    assert poll(agg).hour_event_count == 0
    monkeypatch.setattr(config, "CASCADE_V2_WINDOW_MINUTES", 120)
    assert poll(agg).hour_event_count == 1


def test_steady_flow_has_acceleration_one_for_any_window(clock, monkeypatch):
    monkeypatch.setattr(config, "CASCADE_V2_WINDOW_MINUTES", 240)
    src = FakeSource(clock)
    for m in range(240):
        src.add(m + 0.5)
    assert poll(LiquidationAggregator(src)).acceleration == pytest.approx(1.0)


def _cascade_state(clock):
    src = FakeSource(clock)
    for _ in range(4):
        src.add(5, usd=200_000)
    state = AgentState(prices={"SOL": 100.0})
    state.liquidation_stats = asyncio.run(LiquidationAggregator(src).poll(["SOL"]))
    state.liquidation_stats_updated = clock["ms"] / 1000
    return state


def test_cascade_trades_with_the_cascade_and_respects_staleness(clock):
    state, strat = _cascade_state(clock), LiquidationCascadeV2Strategy(None)
    sig = asyncio.run(strat.generate_signal(state))
    assert (sig.coin, sig.direction) == ("SOL", "SHORT")
    state.liquidation_stats_updated = 0.0  # age unknown
    assert asyncio.run(strat.generate_signal(state)) is None


def test_cascade_max_hold():
    strat = LiquidationCascadeV2Strategy(None)
    limit = config.CASCADE_V2_MAX_HOLD_SECONDS
    fresh = SimpleNamespace(coin="SOL", side="short", entry_time=time.time() - limit + 60)
    old = SimpleNamespace(coin="SOL", side="short", entry_time=time.time() - limit - 1)
    assert asyncio.run(strat.should_exit(fresh, AgentState())) is None
    assert "max hold" in asyncio.run(strat.should_exit(old, AgentState()))
