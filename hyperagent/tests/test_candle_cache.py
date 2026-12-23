"""CandleCache: closed bars only, fresh at bar close, fail closed, thread-safe."""

import asyncio
import threading

import pytest

from hyperagent.core import candle_cache
from hyperagent.core.candle_cache import CandleCache

H = 3_600_000
T0 = 1_798_020_000_000 // (4 * H) * (4 * H)  # a 4h (and 1h) bar boundary


class FakeInfo:
    """Serves aligned bars up to the current time, unfinished one included."""

    def __init__(self, clock, interval_ms=H):
        self.clock, self.iv, self.calls = clock, interval_ms, 0
        self.error, self.lag_bars, self.gate = None, 0, None

    def candles_snapshot(self, coin, interval, start, end):
        self.calls += 1
        if self.gate:
            self.gate.wait(2)
        if self.error:
            raise self.error
        end -= self.lag_bars * self.iv
        first = -(-start // self.iv) * self.iv
        now = self.clock["ms"]
        return [{"t": t, "T": t + self.iv - 1, "final": t + self.iv <= now}
                for t in range(first, end + 1, self.iv)]


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": T0 + 30 * 60_000}
    monkeypatch.setattr(candle_cache.time, "time", lambda: now["ms"] / 1000)
    return now


@pytest.fixture
def info(clock):
    return FakeInfo(clock)


def get(cache, count, interval="1h", coin="BTC"):
    return asyncio.run(cache.get(coin, interval, count))


def test_excludes_unfinished_bar_and_still_returns_count(info, clock):
    out = get(CandleCache(info), 100)
    assert len(out) == 100
    assert out[-1]["t"] == T0 - H
    assert all(c["T"] < clock["ms"] for c in out)


def test_refetches_right_after_bar_close_but_not_before(info, clock):
    cache = CandleCache(info)
    get(cache, 10)
    clock["ms"] = T0 + H - 1000
    get(cache, 10)
    assert info.calls == 1
    clock["ms"] = T0 + H + 3000
    assert get(cache, 10)[-1]["t"] == T0
    assert info.calls == 2


def test_4h_window_is_not_served_past_the_close(clock):
    info = FakeInfo(clock, 4 * H)
    cache = CandleCache(info)
    clock["ms"] = T0 - 60_000  # one minute before the 4h close
    get(cache, 5, "4h")
    clock["ms"] = T0 + 3000
    last = get(cache, 5, "4h")[-1]
    assert last["t"] == T0 - 4 * H and last["final"]


def test_just_ended_bar_waits_for_settlement(info, clock):
    clock["ms"] = T0 + 500
    assert get(CandleCache(info), 5)[-1]["t"] == T0 - 2 * H


def test_larger_count_refetches_and_smaller_never_shrinks_window(info, clock):
    cache = CandleCache(info)
    assert len(get(cache, 10)) == 10
    assert len(get(cache, 200)) == 200
    assert len(get(cache, 10)) == 10
    assert info.calls == 2
    clock["ms"] += H  # the refresh keeps the larger window
    assert len(get(cache, 10)) == 10
    assert len(get(cache, 200)) == 200
    assert info.calls == 3


def test_failure_returns_nothing_not_stale_and_is_not_cached(info, clock):
    cache = CandleCache(info)
    get(cache, 10)
    clock["ms"] += 5 * H
    info.error = RuntimeError("boom")
    assert get(cache, 10) == []
    assert get(cache, 10) == []
    assert info.calls == 2  # no hammering
    info.error = None
    clock["ms"] += 31_000
    assert get(cache, 10)[-1]["t"] == T0 + 4 * H


def test_rate_limit_pauses_every_key(info, clock):
    cache = CandleCache(info)
    info.error = RuntimeError("429")
    info.error.status_code = 429
    assert get(cache, 10) == []
    info.error = None
    assert get(cache, 10, coin="ETH") == []
    assert info.calls == 1
    clock["ms"] += 61_000
    assert len(get(cache, 10, coin="ETH")) == 10


def test_missing_latest_bar_is_not_accepted(info, clock):
    info.lag_bars = 2
    cache = CandleCache(info)
    assert get(cache, 10) == []
    info.lag_bars = 0
    clock["ms"] += 31_000
    assert len(get(cache, 10)) == 10


def test_threads_with_their_own_event_loops_share_one_fetch(info):
    cache = CandleCache(info)
    info.gate = threading.Event()
    results, errors = [], []

    async def two():
        return await asyncio.gather(cache.get("BTC", "1h", 10), cache.get("BTC", "1h", 10))

    def worker():
        try:
            results.extend(asyncio.run(two()))
        except Exception as e:  # e.g. "bound to a different event loop"
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    threading.Timer(0.1, info.gate.set).start()
    [t.join(5) for t in threads]
    assert not errors
    assert [len(r) for r in results] == [10] * 8
    assert info.calls == 1
