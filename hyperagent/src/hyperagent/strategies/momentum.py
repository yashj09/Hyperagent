"""
Enhanced Momentum strategy — weighted 6-signal scoring system.

Replaces the old equal-weight voting with research-calibrated weighted
scoring, ADX gate, multi-timeframe confirmation, and momentum-oriented
indicator logic (not reversal). Uses closed candles only.

Signals (100 total):
  RSI(8) momentum (40/60 thresholds): 20 pts
  MACD(14,23,9) + histogram slope:    20 pts
  EMA crossover (7 vs 26):            15 pts
  Bollinger %B direction:             15 pts
  Volume-weighted 12h momentum:       15 pts
  4h EMA trend confirmation:          15 pts

Gate: ADX(14) >= MOMENTUM_ADX_GATE (no signals in choppy markets).
"""

import logging
from typing import List, Optional

import pandas as pd
import ta
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import AgentState, Signal
from hyperagent.strategies.base import BaseStrategy, has_nan

logger = logging.getLogger(__name__)


class MomentumStrategy(BaseStrategy):

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    @property
    def name(self) -> str:
        return "Momentum"

    @property
    def description(self) -> str:
        return (
            "Weighted 6-signal scoring: RSI, MACD+slope, EMA crossover, "
            "BB %B, volume-momentum, 4h confirmation. ADX gate filters "
            "choppy markets."
        )

    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        best_signal: Optional[Signal] = None
        best_score: float = 0
        diag = self.tick
        unavailable = self.unavailable_coins(state)
        # EMAs need about 3x their period before the arbitrary starting value
        # stops mattering, so grow the window when the user raises a period.
        count = max(
            config.MOMENTUM_CANDLE_COUNT,
            3 * config.MOMENTUM_EMA_SLOW,
            3 * (config.MOMENTUM_MACD_SLOW + config.MOMENTUM_MACD_SIGNAL),
        )
        htf_count = max(config.MOMENTUM_HTF_CANDLE_COUNT, 3 * config.TREND_EMA_SLOW)

        for coin in config.MONITORED_ASSETS:
            price = state.prices.get(coin)
            if not price:
                if diag:
                    diag.coins_skipped_no_data += 1
                continue
            if diag:
                diag.coins_evaluated += 1

            if coin in unavailable:
                if diag:
                    diag.reject("unavailable")
                continue

            # Regime gate: skip ranging markets entirely. Momentum trades lose
            # systematically in chop; regime detector marks these.
            regime = state.regime.get(coin, "unknown")
            if regime == "unknown":
                if diag:
                    diag.reject("regime_unknown")
                continue
            if regime == "ranging":
                if diag:
                    diag.reject("regime_ranging")
                continue

            candles = await self.candle_cache.get(
                coin, config.MOMENTUM_CANDLE_INTERVAL, count
            )
            if not candles or len(candles) < 30:
                if diag:
                    diag.reject("candles_missing")
                continue

            bar_ts = candles[-1]["t"]
            if self.traded_on_bar(state, coin, bar_ts):
                if diag:
                    diag.reject("already_traded_bar")
                continue

            closes = pd.Series([float(c["c"]) for c in candles])
            highs = pd.Series([float(c["h"]) for c in candles])
            lows = pd.Series([float(c["l"]) for c in candles])
            volumes = pd.Series([float(c.get("v", 0)) for c in candles])

            adx_ind = ta.trend.ADXIndicator(highs, lows, closes, window=14)
            adx_val = adx_ind.adx().iloc[-1]
            if adx_val < config.MOMENTUM_ADX_GATE:
                if diag:
                    diag.reject("adx_below_gate")
                    diag.note_candidate(
                        coin, adx_val, f"ADX={adx_val:.1f}<{config.MOMENTUM_ADX_GATE}"
                    )
                continue

            scores = self._compute_scores(closes, volumes)
            if scores is None or has_nan(adx_val):
                if diag:
                    diag.reject("candles_missing")
                continue
            bull_score, bear_score, details = scores

            htf_candles = await self.candle_cache.get(
                coin, config.MOMENTUM_HTF_INTERVAL, htf_count
            )
            htf_bull, htf_bear = 0, 0
            htf_state = "no data"
            if htf_candles:
                htf_closes = pd.Series([float(c["c"]) for c in htf_candles])
                ema_htf_fast = ta.trend.EMAIndicator(
                    htf_closes, window=config.TREND_EMA_FAST
                ).ema_indicator().iloc[-1]
                ema_htf_slow = ta.trend.EMAIndicator(
                    htf_closes, window=config.TREND_EMA_SLOW
                ).ema_indicator().iloc[-1]
                if not has_nan(ema_htf_fast, ema_htf_slow):
                    if ema_htf_fast > ema_htf_slow:
                        htf_bull, htf_state = 15, "up"
                    elif ema_htf_fast < ema_htf_slow:
                        htf_bear, htf_state = 15, "down"
                    else:
                        htf_state = "flat"

            total_bull = bull_score + htf_bull
            total_bear = bear_score + htf_bear

            # Track best score seen even if below threshold — gives users a
            # "closest miss" readout on the dashboard.
            if diag:
                peek = max(total_bull, total_bear)
                peek_dir = "LONG" if total_bull >= total_bear else "SHORT"
                diag.note_candidate(coin, peek, f"{peek_dir} bull={total_bull:.0f} bear={total_bear:.0f}")

            threshold = max(config.MOMENTUM_VOTE_THRESHOLD, config.STRATEGY_SCORE_MIN)
            if total_bull >= threshold and total_bull > total_bear:
                direction = "LONG"
                score = total_bull
            elif total_bear >= threshold and total_bear > total_bull:
                direction = "SHORT"
                score = total_bear
            else:
                if diag:
                    diag.reject("score_below_threshold")
                continue

            # HTF confirmation is now a scoring bonus (baked into total_bull/bear
            # via htf_bull/htf_bear +15), not a hard gate. Previously this was
            # a hard reject — but a 1h score of 85 being killed by a neutral 4h
            # EMA is too brittle on crypto where 4h can lag 1h by 2-3 bars
            # during fresh moves. We downgrade HIGH→MEDIUM confidence instead
            # so sizing (via conv_scalar = score/75) auto-shrinks unconfirmed
            # trades.
            htf_aligned = (direction == "LONG" and htf_bull > 0) or (
                direction == "SHORT" and htf_bear > 0
            )

            if score <= best_score:
                continue

            best_score = score
            # HIGH conviction requires HTF alignment; unconfirmed signals cap
            # at MEDIUM so risk.calculate_position_size shrinks them.
            if score >= 75 and htf_aligned:
                confidence = "HIGH"
            else:
                confidence = "MEDIUM"

            best_signal = Signal(
                coin=coin,
                direction=direction,
                strategy="momentum",
                score=score,
                confidence=confidence,
                reason=(
                    f"Score {score:.0f}/100 {direction} | ADX={adx_val:.0f} | "
                    f"{details} | 4h={htf_state}"
                ),
                # Wider than the trail, so it only sets the exchange backup stop.
                stop_loss_pct=0.015,
                take_profit_pct=0.035,
                trailing_stop_pct=0.012,
                bar_ts=bar_ts,
            )

        return best_signal

    def _compute_scores(
        self, closes: pd.Series, volumes: pd.Series
    ) -> Optional[tuple]:
        """(bull, bear, details), or None if any indicator lacks data."""
        bull = 0.0
        bear = 0.0
        parts: List[str] = []

        rsi = ta.momentum.RSIIndicator(
            closes, window=config.MOMENTUM_RSI_PERIOD
        ).rsi().iloc[-1]
        if rsi > config.MOMENTUM_RSI_BULL:
            bull += 20
            parts.append(f"RSI={rsi:.0f}↑")
        elif rsi < config.MOMENTUM_RSI_BEAR:
            bear += 20
            parts.append(f"RSI={rsi:.0f}↓")
        else:
            parts.append(f"RSI={rsi:.0f}")

        macd = ta.trend.MACD(
            closes,
            window_slow=config.MOMENTUM_MACD_SLOW,
            window_fast=config.MOMENTUM_MACD_FAST,
            window_sign=config.MOMENTUM_MACD_SIGNAL,
        )
        hist = macd.macd_diff()
        hist_val = hist.iloc[-1]
        hist_prev = hist.iloc[-2]
        hist_slope_up = hist_val > hist_prev
        hist_slope_down = hist_val < hist_prev

        if hist_val > 0 and hist_slope_up:
            bull += 20
            parts.append("MACD↑")
        elif hist_val < 0 and hist_slope_down:
            bear += 20
            parts.append("MACD↓")
        elif hist_val > 0:
            bull += 10
            parts.append("MACD+")
        elif hist_val < 0:
            bear += 10
            parts.append("MACD-")

        ema_fast = ta.trend.EMAIndicator(
            closes, window=config.MOMENTUM_EMA_FAST
        ).ema_indicator().iloc[-1]
        ema_slow = ta.trend.EMAIndicator(
            closes, window=config.MOMENTUM_EMA_SLOW
        ).ema_indicator().iloc[-1]
        if ema_fast > ema_slow:
            bull += 15
            parts.append("EMA↑")
        elif ema_fast < ema_slow:
            bear += 15
            parts.append("EMA↓")

        bb = ta.volatility.BollingerBands(
            closes,
            window=config.MOMENTUM_BB_PERIOD,
            window_dev=config.MOMENTUM_BB_STD,
        )
        pct_b = bb.bollinger_pband().iloc[-1]
        if has_nan(rsi, hist_val, hist_prev, ema_fast, ema_slow, pct_b):
            return None
        if pct_b > 0.6:
            bull += 15
            parts.append(f"%B={pct_b:.2f}↑")
        elif pct_b < 0.4:
            bear += 15
            parts.append(f"%B={pct_b:.2f}↓")
        else:
            parts.append(f"%B={pct_b:.2f}")

        if len(closes) >= 20:
            # 12 bars back from the last one is index -13.
            ret_12h = (closes.iloc[-1] - closes.iloc[-13]) / closes.iloc[-13]
            avg_vol = volumes.iloc[-20:].mean()
            cur_vol = volumes.iloc[-1]
            vol_ratio = cur_vol / avg_vol if avg_vol > 0 else 1.0
            weighted_mom = ret_12h * min(vol_ratio, 3.0)

            if weighted_mom > 0.005:
                bull += 15
                parts.append(f"VMom={weighted_mom:+.3f}")
            elif weighted_mom < -0.005:
                bear += 15
                parts.append(f"VMom={weighted_mom:+.3f}")
            else:
                parts.append(f"VMom={weighted_mom:+.3f}")

        return bull, bear, " ".join(parts)
