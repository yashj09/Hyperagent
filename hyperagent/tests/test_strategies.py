"""Strategies and regime detector on synthetic closed candles."""

import asyncio
import math
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import ta

from hyperagent import config
from hyperagent.core.regime import RegimeDetector
from hyperagent.core.state import ActivePosition, AgentState, Signal
from hyperagent.strategies import (
    BaseStrategy,
    FundingSniperStrategy,
    MomentumStrategy,
    PairsReversionStrategy,
    TrendFollowerStrategy,
    VolatilityBreakoutStrategy,
    funding_sniper,
)
from hyperagent.strategies.base import has_nan

MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
END = 1_798_012_800_000


def bars(closes, interval="1h", vols=None, wick=0.002, end=END):
    iv, n = MS[interval], len(closes)
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        t = end - (n - i) * iv
        out.append({
            "t": t, "T": t + iv - 1, "o": str(o), "c": str(c),
            "h": str(max(o, c) * (1 + wick)), "l": str(min(o, c) * (1 - wick)),
            "v": str(vols[i] if vols is not None else 100.0),
        })
    return out


class FakeCache:
    def __init__(self, data):
        self.data, self.requests = data, []

    async def get(self, coin, interval, count):
        self.requests.append((coin, interval, count))
        return self.data.get((coin, interval), [])[-count:]


def mirrored(candles):
    """The same series upside down (100 stays 100): longs become shorts."""
    return [{**c, "o": str(1e4 / float(c["o"])), "c": str(1e4 / float(c["c"])),
             "h": str(1e4 / float(c["l"])), "l": str(1e4 / float(c["h"]))} for c in candles]


def rising(n, step=0.004, seed=1, noise=0.002):
    rng = np.random.default_rng(seed)
    return list(100 * np.exp(np.cumsum(step + rng.normal(0, noise, n))))


def flat(n):
    """Alternating closes: no direction, so ADX decays towards zero."""
    return [100.0 + (0.2 if i % 2 else -0.2) for i in range(n)]


def state_for(*coins, regime="trending", price=100.0):
    return AgentState(prices={c: price for c in coins}, regime={c: regime for c in coins},
                      funding_updated=time.time())


def pullback_price(candles):
    """A price at the fast EMA, where the trend follower enters."""
    closes = pd.Series([float(c["c"]) for c in candles])
    return float(ta.trend.EMAIndicator(closes, config.TREND_EMA_FAST).ema_indicator().iloc[-1])


def position(coin, side, strategy="t", bar_ts=None):
    sig = Signal(coin, side.upper(), strategy, 60, "MEDIUM", "", bar_ts=bar_ts)
    return ActivePosition(coin, side, 100, 100, 1, 98, 104, 98, 100, sig, 0.0)


def signal(strat, state):
    strat.begin_tick("t")
    return asyncio.run(strat.generate_signal(state))


def exit_reason(strat, pos, state=None):
    return asyncio.run(strat.should_exit(pos, state or AgentState()))


# --- momentum ---------------------------------------------------------------

def momentum_data(coins=("BTC",), htf=300, ltf=300):
    data = {}
    for c in coins:
        closes = rising(ltf)
        closes[-1] = closes[-2] * 1.02  # accelerating, so MACD slope is up
        data[c, "1h"] = bars(closes)
        data[c, "4h"] = bars(rising(htf), "4h")
    return data


def test_momentum_4h_confirmation_works_and_high_is_reachable():
    cache = FakeCache(momentum_data())
    sig = signal(MomentumStrategy(None, cache), state_for("BTC"))
    assert (sig.direction, sig.score, sig.confidence) == ("LONG", 100, "HIGH")
    assert "4h=up" in sig.reason
    assert sig.bar_ts == cache.data["BTC", "1h"][-1]["t"]
    assert next(n for _, iv, n in cache.requests if iv == "4h") >= 3 * config.TREND_EMA_SLOW


def test_momentum_short_4h_history_gives_no_bonus():
    sig = signal(MomentumStrategy(None, FakeCache(momentum_data(htf=40))), state_for("BTC"))
    assert (sig.score, sig.confidence) == (85, "MEDIUM")
    assert "4h=no data" in sig.reason


def test_momentum_undefined_indicator_is_no_data_not_bearish():
    config.MOMENTUM_EMA_SLOW = 100
    strat = MomentumStrategy(None, FakeCache(momentum_data(ltf=60)))
    assert signal(strat, state_for("BTC")) is None
    assert strat.tick.gate_rejections == {"candles_missing": 1}


def test_momentum_window_grows_with_the_ema_knob():
    config.MOMENTUM_EMA_SLOW = 100
    assert signal(MomentumStrategy(None, FakeCache(momentum_data(ltf=400))), state_for("BTC"))


def test_momentum_12h_return_spans_twelve_bars():
    closes = [100.0] * 88 + [110.0] * 12  # the move is exactly 12 bars back
    closes = [c + 0.01 * (i % 2) for i, c in enumerate(closes)]
    _, _, detail = MomentumStrategy(None, FakeCache({}))._compute_scores(
        pd.Series(closes), pd.Series([1.0] * 100)
    )
    assert "VMom=+0.100" in detail


# --- shared gates -----------------------------------------------------------

@pytest.mark.parametrize("cls", [MomentumStrategy, TrendFollowerStrategy])
@pytest.mark.parametrize("regime", [None, "unknown"])
def test_unknown_regime_blocks_entries(cls, regime):
    data = momentum_data()
    price = pullback_price(data["BTC", "4h"])
    strat = cls(None, FakeCache(data))
    assert signal(strat, state_for("BTC", price=price))
    state = state_for("BTC", regime=regime, price=price)
    if regime is None:
        state.regime = {}
    assert signal(strat, state) is None
    assert strat.tick.gate_rejections == {"regime_unknown": 1}


def test_scout_floor_applies_to_momentum():
    config.STRATEGY_SCORE_MIN = 90
    strat = MomentumStrategy(None, FakeCache(momentum_data(htf=40)))
    assert signal(strat, state_for("BTC")) is None


def breakout_candles(squeeze_after=False, volume=300.0):
    closes = [100 + 0.05 * math.sin(i) for i in range(40)]
    wick = 0.003
    if squeeze_after:  # wide closes (no squeeze) before the breakout
        closes = [100 + (3 if (i // 5) % 2 else -3) for i in range(40)]
    closes[-2] = closes[-3] + (2.0 if not squeeze_after else 8.0)
    closes[-1] = closes[-2] + 0.3
    vols = [100.0] * 38 + [volume, 100.0]
    return bars(closes, "15m", vols, wick)


SCENARIOS = {
    "momentum": (MomentumStrategy, lambda c: {(c, "1h"): momentum_data()["BTC", "1h"],
                                              (c, "4h"): momentum_data()["BTC", "4h"]}),
    "trend": (TrendFollowerStrategy, lambda c: {(c, "4h"): bars(rising(300), "4h")}),
    "breakout": (VolatilityBreakoutStrategy, lambda c: {(c, "15m"): breakout_candles()}),
}


@pytest.mark.parametrize("name", SCENARIOS)
@pytest.mark.parametrize("why", ["held", "untracked", "ignored", "skipped", "traded_bar"])
def test_blocked_coin_does_not_starve_others(name, why):
    cls, make = SCENARIOS[name]
    data = {**make("BTC"), **make("ETH")}
    price = pullback_price(next(iter(data.values())))
    state = state_for("BTC", "ETH", price=price)
    strat = cls(None, FakeCache(data))
    first = signal(strat, state)
    assert first.coin == "BTC" and first.bar_ts
    if why == "held":
        state.positions.append(position("BTC", "long"))
    elif why == "untracked":
        state.untracked_coins.add("BTC")
    elif why == "ignored":
        state.reconciliation_ignored.add("BTC")
    elif why == "skipped":
        state.skip_coins.add("BTC")
    else:
        state.trade_history.append(SimpleNamespace(coin="BTC", signal=first))
    assert signal(strat, state).coin == "ETH"


@pytest.mark.parametrize("name", SCENARIOS)
@pytest.mark.parametrize("bearish", [False, True])
def test_direction_follows_the_market(name, bearish):
    cls, make = SCENARIOS[name]
    data = make("BTC")
    if bearish:
        data = {k: mirrored(v) for k, v in data.items()}
    price = pullback_price(next(iter(data.values())))
    sig = signal(cls(None, FakeCache(data)), state_for("BTC", price=price))
    assert sig.direction == ("SHORT" if bearish else "LONG")


GATES = {  # each one alone must stop a signal that otherwise fires
    "trend adx": ("trend", dict(TREND_ADX_THRESHOLD=101), {}, "adx_below_threshold"),
    "trend ranging": ("trend", {}, dict(regime={"BTC": "ranging"}), "regime_not_trending"),
    "trend squeeze": ("trend", {}, dict(regime={"BTC": "squeeze"}), "regime_not_trending"),
    "trend funding": ("trend", {}, dict(funding_rates={"BTC": -0.0004}), "funding_against"),
    "trend score": ("trend", dict(STRATEGY_SCORE_MIN=101), {}, "score_below_min"),
    "momentum adx": ("momentum", dict(MOMENTUM_ADX_GATE=101), {}, "adx_below_gate"),
    "momentum ranging": ("momentum", {}, dict(regime={"BTC": "ranging"}), "regime_ranging"),
    "momentum score": ("momentum", dict(MOMENTUM_VOTE_THRESHOLD=101), {}, "score_below_threshold"),
    "breakout squeeze": ("breakout", dict(BREAKOUT_SQUEEZE_BARS=20), {}, "no_squeeze"),
    "breakout move": ("breakout", dict(BREAKOUT_ATR_MULT=50), {}, "move_below_breakout"),
    "breakout volume": ("breakout", dict(BREAKOUT_VOLUME_MULT=3.1), {}, "volume_too_low"),
    "breakout score": ("breakout", dict(STRATEGY_SCORE_MIN=101), {}, "score_below_min"),
}


@pytest.mark.parametrize("case", GATES)
def test_each_gate_stops_an_otherwise_good_signal(case):
    name, knobs, state_fields, gate = GATES[case]
    cls, make = SCENARIOS[name]
    data = make("BTC")
    strat = cls(None, FakeCache(data))
    state = state_for("BTC", price=pullback_price(next(iter(data.values()))))
    assert signal(strat, state)
    for k, v in knobs.items():
        setattr(config, k, v)
    for k, v in state_fields.items():
        setattr(state, k, v)
    assert signal(strat, state) is None
    assert strat.tick.gate_rejections == {gate: 1}


def test_default_should_exit_is_none():
    assert exit_reason(MomentumStrategy(None, FakeCache({})), position("BTC", "long")) is None


def test_dead_code_is_gone():
    for name in ("FUNDING_PERSISTENCE_PERIODS", "LOG_MAX_LINES", "MIN_ORDER_SIZE_BTC",
                 "PAIRS_CANDLE_COUNT"):
        assert not hasattr(config, name)
    assert not hasattr(BaseStrategy, "bar_close_blocker")
    assert not hasattr(BaseStrategy, "get_config_schema")
    assert has_nan(1.0, float("nan")) and not has_nan(1.0, 0.0)


# --- trend ------------------------------------------------------------------

def test_trend_exits_when_adx_fades():
    pos = position("BTC", "long")
    trending = TrendFollowerStrategy(None, FakeCache({("BTC", "4h"): bars(rising(300), "4h")}))
    faded = TrendFollowerStrategy(None, FakeCache({("BTC", "4h"): bars(flat(300), "4h")}))
    assert exit_reason(trending, pos) is None
    assert "ADX" in exit_reason(faded, pos)
    config.TREND_ADX_EXIT = 0
    assert exit_reason(faded, pos) is None
    assert exit_reason(TrendFollowerStrategy(None, FakeCache({})), pos) is None


def trend(data, price, **state_fields):
    strat = TrendFollowerStrategy(None, FakeCache({("BTC", "4h"): data}))
    state = state_for("BTC", price=price)
    vars(state).update(state_fields)
    return signal(strat, state), strat.tick.gate_rejections


def atr(candles):
    h, l, c = (pd.Series([float(b[k]) for b in candles]) for k in "hlc")
    return ta.volatility.AverageTrueRange(h, l, c, 14).average_true_range().iloc[-1]


@pytest.mark.parametrize("bearish", [False, True])
def test_trend_stops_are_atr_fractions_of_price(bearish):
    data = bars(rising(300), "4h")
    data = mirrored(data) if bearish else data
    price = pullback_price(data)
    sig, _ = trend(data, price)
    for pct, mult in ((sig.stop_loss_pct, config.TREND_STOP_ATR_MULT),
                      (sig.take_profit_pct, config.TREND_TP_ATR_MULT),
                      (sig.trailing_stop_pct, config.TREND_TRAIL_ATR_MULT)):
        assert pct == pytest.approx(mult * atr(data) / price, rel=1e-4)


@pytest.mark.parametrize("side", [1, -1])
def test_trend_waits_for_a_pullback(side):
    data = bars(rising(300), "4h")
    ema, reach = pullback_price(data), config.TREND_PULLBACK_ATR_MULT * atr(data)
    assert trend(data, ema + side * 0.95 * reach)[0]
    assert trend(data, ema + side * 1.05 * reach) == (None, {"pullback_too_far": 1})


def test_trend_short_avoids_paying_the_crowd():
    data = mirrored(bars(rising(300), "4h"))
    price = pullback_price(data)
    assert trend(data, price, funding_rates={"BTC": -0.0004})[0].direction == "SHORT"
    assert trend(data, price, funding_rates={"BTC": 0.0004}) == (None, {"funding_against": 1})


def test_trend_needs_di_and_ema_to_agree():
    up = rising(300)
    data = bars(up + [up[-1] * 0.97 ** i for i in range(1, 6)], "4h")  # EMAs still up
    assert trend(data, pullback_price(data)) == (None, {"di_ema_disagree": 1})


def test_trend_supports_the_longest_adx_and_ema_knobs():
    config.TREND_EMA_SLOW, config.TREND_ADX_PERIOD = 200, 50
    data = {("BTC", "4h"): bars(rising(700), "4h")}
    price = pullback_price(data["BTC", "4h"])
    assert signal(TrendFollowerStrategy(None, FakeCache(data)), state_for("BTC", price=price))


# --- breakout ---------------------------------------------------------------

def test_breakout_needs_volume():
    strat = VolatilityBreakoutStrategy(None, FakeCache({("BTC", "15m"): breakout_candles(volume=110.0)}))
    assert signal(strat, state_for("BTC")) is None
    assert strat.tick.gate_rejections == {"volume_too_low": 1}


def test_breakout_needs_the_squeeze_before_the_move():
    ok = VolatilityBreakoutStrategy(None, FakeCache({("BTC", "15m"): breakout_candles()}))
    sig = signal(ok, state_for("BTC"))
    assert sig.direction == "LONG" and "Vol: 3.0x" in sig.reason
    late = VolatilityBreakoutStrategy(None, FakeCache({}))
    n = 40
    # Wide closes with narrow bars, then two bars whose range is huge: Keltner
    # only exceeds Bollinger from the breakout bar on.
    c = pd.Series([100 + (3 if i % 2 else -3) for i in range(n)], dtype=float)
    h, l = c + 0.1, c - 0.1
    h.iloc[-2:], l.iloc[-2:] = 400.0, 1.0
    assert not late._detect_squeeze(c, h, l)


# --- pairs ------------------------------------------------------------------

def pair_data(shock, n=120, seed=3, beta=1.0, a="BTC", b="ETH"):
    """log(a) = beta*log(b) + small noise, with the last spread shocked."""
    rng = np.random.default_rng(seed)
    x = 5 + np.cumsum(rng.normal(0, 0.01, n))
    y = 3 + beta * x + rng.normal(0, 0.002, n)
    y[-1] = 3 + beta * x[-1] + shock
    return {(a, "1h"): bars(list(np.exp(y))), (b, "1h"): bars(list(np.exp(x)))}


def pairs(shock, **kw):
    return PairsReversionStrategy(None, FakeCache(pair_data(shock, **kw)))


def zscore(strat):
    return asyncio.run(strat._compute_zscore("BTC", "ETH"))[0]


@pytest.mark.parametrize("sign", [1, -1])
def test_pairs_fires_at_the_configured_entry(sign):
    shock = next(s for s in np.arange(0, 0.02, 0.0001)
                 if config.PAIRS_ZSCORE_ENTRY <= abs(zscore(pairs(sign * s))) < 1.6
                 and zscore(pairs(sign * s)) * sign > 0)
    strat = pairs(sign * shock)
    sig = signal(strat, state_for("BTC", "ETH"))
    assert sig is not None and sig.score >= config.STRATEGY_SCORE_MIN
    assert sig.direction == ("SHORT" if sign > 0 else "LONG")
    assert sig.hedge_direction == ("LONG" if sign > 0 else "SHORT")
    assert sig.bar_ts == END - MS["1h"]
    config.PAIRS_ZSCORE_ENTRY = 1.9
    assert signal(strat, state_for("BTC", "ETH")) is None


def test_pairs_does_not_enter_beyond_stop():
    strat = pairs(0.05)
    assert zscore(strat) > config.PAIRS_ZSCORE_STOP
    assert signal(strat, state_for("BTC", "ETH")) is None
    assert "zscore_beyond_stop" in strat.tick.gate_rejections


def test_pairs_needs_correlated_returns():
    strat = pairs(0.005)
    assert signal(strat, state_for("BTC", "ETH"))
    config.PAIRS_MIN_CORRELATION = 0.999
    assert signal(strat, state_for("BTC", "ETH")) is None
    assert strat.tick.gate_rejections == {"correlation_too_low": 1}


def test_pair_legs_only_carry_disaster_stops():
    sig = signal(pairs(0.005), state_for("BTC", "ETH"))
    # A missing one would fall back to the 1.5-3.5% single-position defaults.
    assert (sig.stop_loss_pct, sig.trailing_stop_pct, sig.take_profit_pct) == (0.15,) * 3


def test_pairs_rejects_negative_hedge_ratio():
    config.PAIRS_MIN_CORRELATION = -1.0
    strat = pairs(0.005, beta=-1.0)
    assert signal(strat, state_for("BTC", "ETH")) is None
    assert "hedge_ratio_not_positive" in strat.tick.gate_rejections


def test_pairs_correlation_is_on_returns():
    rng = np.random.default_rng(5)  # independent noise, common drift only
    data = {(c, "1h"): bars(list(np.exp(np.arange(120) * 0.01 + rng.normal(0, 0.003, 120))))
            for c in ("BTC", "ETH")}
    strat = PairsReversionStrategy(None, FakeCache(data))
    assert abs(asyncio.run(strat._compute_zscore("BTC", "ETH"))[1]) < 0.4


def test_pairs_aligns_legs_by_time():
    data = pair_data(0.0)
    expected = zscore(PairsReversionStrategy(None, FakeCache(dict(data))))
    data["BTC", "1h"].append({**data["BTC", "1h"][-1], "t": END, "c": "1"})
    assert zscore(PairsReversionStrategy(None, FakeCache(data))) == pytest.approx(expected)


def test_pairs_fetch_follows_the_lookback():
    config.PAIRS_LOOKBACK_HOURS = 200
    strat = pairs(0.0, n=300)
    zscore(strat)
    assert strat.candle_cache.requests == [("BTC", "1h", 202), ("ETH", "1h", 202)]


@pytest.mark.parametrize("why", ["held", "skipped", "disabled"])
@pytest.mark.parametrize("leg", ["BTC", "ETH"])
def test_pairs_skips_when_either_leg_is_unavailable(leg, why):
    data = {**pair_data(0.006), **pair_data(0.006, a="SOL", b="AVAX")}
    strat = PairsReversionStrategy(None, FakeCache(data))
    state = state_for("BTC", "ETH", "SOL", "AVAX")
    assert signal(strat, state).coin == "BTC"
    if why == "held":
        state.positions.append(position(leg, "long"))
    elif why == "skipped":
        state.skip_coins.add(leg)
    else:
        config.MONITORED_ASSETS = [c for c in config.MONITORED_ASSETS if c != leg]
    assert signal(strat, state).coin == "SOL"


@pytest.mark.parametrize("sign", [1, -1])
def test_pairs_exit_is_the_same_from_both_legs(sign):
    legs = [position("BTC", "short" if sign > 0 else "long"),
            position("ETH", "long" if sign > 0 else "short")]
    for shock, expected in ((0.005, None), (-0.005, "reverted"), (0.05, "blew out")):
        strat = pairs(sign * shock)
        for leg in legs:
            reason = exit_reason(strat, leg)
            assert (reason is None) if expected is None else (expected in reason)


def test_pairs_exit_level_is_configurable_and_missing_data_is_none():
    strat, leg = pairs(0.003), position("BTC", "short")
    z = zscore(strat)
    assert 0 < z < 2 and exit_reason(strat, leg) is None
    config.PAIRS_ZSCORE_EXIT = z + 0.1
    assert "reverted" in exit_reason(strat, leg)
    data = pair_data(0.05)
    del data["ETH", "1h"]
    assert exit_reason(PairsReversionStrategy(None, FakeCache(data)), leg) is None
    assert exit_reason(strat, position("DOGE", "short")) is None


# --- funding ----------------------------------------------------------------

def funding_strat(coins=("BTC", "ETH")):
    data = {(c, iv): bars(flat(60), iv) for c in coins for iv in ("1h", "4h")}
    return FundingSniperStrategy(None, FakeCache(data))


def test_funding_apr_is_hourly():
    state = state_for("BTC")
    state.funding_rates["BTC"] = 0.0001
    sig = signal(funding_strat(), state)
    assert sig.direction == "SHORT" and "~88% APR" in sig.reason


@pytest.mark.parametrize("rate,with_trend", [(0.0001, "SHORT"), (-0.0001, "LONG")])
@pytest.mark.parametrize("interval", ["1h", "4h"])
def test_funding_does_not_fade_a_strong_trend(rate, with_trend, interval):
    strat, state = funding_strat(), state_for("BTC")
    state.funding_rates["BTC"] = rate
    up = bars(rising(60, step=0.01), interval)
    helps, hurts = (mirrored(up), up) if with_trend == "SHORT" else (up, mirrored(up))
    strat.candle_cache.data["BTC", interval] = helps
    assert signal(strat, state).direction == with_trend
    strat.candle_cache.data["BTC", interval] = hurts
    assert signal(strat, state) is None
    assert strat.tick.gate_rejections == {"trend_against_carry": 1}


def test_stale_funding_neither_enters_nor_exits():
    state, pos = state_for("BTC"), position("BTC", "long")
    state.funding_rates["BTC"] = 0.0001
    state.funding_updated = time.time() - config.FUNDING_MAX_AGE_SEC + 5
    assert signal(funding_strat(), state)
    assert "flipped" in exit_reason(funding_strat(), pos, state)
    for updated in (time.time() - config.FUNDING_MAX_AGE_SEC - 5, 0.0):
        state.funding_updated = updated
        strat = funding_strat()
        assert signal(strat, state) is None and "stale" in strat.tick.blocker
        assert exit_reason(strat, pos, state) is None


def test_funding_window_opens_before_the_hour(monkeypatch):
    config.FUNDING_SETTLEMENT_WINDOW = 600
    state = state_for("BTC")
    state.funding_rates["BTC"] = 0.0001
    monkeypatch.setattr(funding_sniper.time, "time", lambda: 3600 * 10 + 60)
    assert signal(funding_strat(), state) is None
    state.funding_updated = 3600 * 11 - 300
    monkeypatch.setattr(funding_sniper.time, "time", lambda: 3600 * 11 - 300)
    assert signal(funding_strat(), state)


@pytest.mark.parametrize("missing", ["1h", "4h"])
def test_funding_trend_filter_fails_closed(missing):
    strat = funding_strat()
    strat.candle_cache.data["BTC", missing] = []
    state = state_for("BTC")
    state.funding_rates["BTC"] = 0.0001
    assert signal(strat, state) is None
    assert strat.tick.gate_rejections == {"candles_missing": 1}


def test_funding_skips_held_coin():
    state = state_for("BTC", "ETH")
    state.funding_rates.update(BTC=0.0002, ETH=0.0001)
    state.positions.append(position("BTC", "short"))
    assert signal(funding_strat(), state).coin == "ETH"


@pytest.mark.parametrize("side,rate,expected", [
    ("short", 0.0001, None), ("long", -0.0001, None),
    ("short", 0.00002, "normalised"), ("long", -0.00002, "normalised"),
    ("short", -0.0001, "flipped"), ("long", 0.0001, "flipped"),
    ("short", None, None),
])
def test_funding_exit(side, rate, expected):
    state = AgentState(funding_rates={} if rate is None else {"BTC": rate},
                       funding_updated=time.time())
    reason = exit_reason(funding_strat(), position("BTC", side), state)
    assert (reason is None) if expected is None else (expected in reason)


# --- regime -----------------------------------------------------------------

def test_regime_failure_replaces_the_old_label(monkeypatch):
    async def no_sleep(_):
        pass

    monkeypatch.setattr("hyperagent.core.regime.asyncio.sleep", no_sleep)

    class Broken:
        async def get(self, *a):
            raise RuntimeError("x")

    for cache in (Broken(), FakeCache({})):
        state = state_for("BTC")
        asyncio.run(RegimeDetector(None, cache).update(state))
        assert state.regime["BTC"] == "unknown"


def classify(closes):
    det = RegimeDetector(None, FakeCache({("BTC", "4h"): bars(closes, "4h")}))
    return asyncio.run(det._classify("BTC"))[0]


def test_regime_labels():
    widening = [100 + (0.2 + i / 100) * (1 if i % 2 else -1) for i in range(100)]
    trend_up = [100 * math.exp(0.0002 * i ** 1.5) for i in range(100)]
    assert classify(widening) == "ranging"
    assert classify(trend_up) == "trending"
    config.REGIME_ADX_TRENDING = 101
    assert classify(trend_up) == "transitioning"
    assert classify([100 + (c - 100) / (1 + i / 5) for i, c in enumerate(widening)]) == "squeeze"


def test_regime_squeeze_percentile_ignores_warmup_bars():
    # 81 of 100 bars have a band width. Rank the last one 17th of 81 (21%):
    # not a squeeze, though 17/100 would be.
    for seed in range(300):
        rng = np.random.default_rng(seed)
        closes = list(100 * np.exp(np.cumsum(rng.normal(0, 0.01, 100))))
        w = ta.volatility.BollingerBands(pd.Series(closes), 20, 2).bollinger_wband()
        if (w < w.iloc[-1]).sum() == 17:
            break
    else:
        pytest.fail("no suitable series")
    assert classify(closes) != "squeeze"
