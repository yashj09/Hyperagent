"""
Volatility Squeeze Breakout strategy.

Detects Bollinger Band squeeze (BB inside Keltner Channel) as a
compression signal, then trades the breakout with ATR-adaptive
thresholds and volume confirmation.

Works on closed 15m candles: [-2] is the breakout bar, [-1] the continuation
bar, and the squeeze must have happened before the breakout bar.
Thresholds: BREAKOUT_ATR_MULT, BREAKOUT_SQUEEZE_BARS, BREAKOUT_VOLUME_MULT.
Exits: 5% TP and a 2% trail. The trail starts inside the 2.5% hard stop, so
that stop only sets the exchange backup stop.
"""

import logging
from typing import Optional

import pandas as pd
import ta
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import AgentState, Signal
from hyperagent.strategies.base import BaseStrategy, has_nan

logger = logging.getLogger(__name__)


class VolatilityBreakoutStrategy(BaseStrategy):

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    @property
    def name(self) -> str:
        return "Volatility Breakout"

    @property
    def description(self) -> str:
        return (
            "Detects Bollinger squeeze (BB inside Keltner), then trades "
            "the breakout with ATR-adaptive thresholds, volume confirmation, "
            "and continuation check. 15m candles, all 8 assets."
        )

    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        best_signal: Optional[Signal] = None
        best_score: float = 0
        diag = self.tick
        unavailable = self.unavailable_coins(state)

        for coin in config.MONITORED_ASSETS:
            price = state.prices.get(coin, 0)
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

            candles = await self.candle_cache.get(
                coin, config.BREAKOUT_CANDLE_INTERVAL, config.BREAKOUT_LOOKBACK_CANDLES
            )
            if not candles or len(candles) < 25:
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

            atr = ta.volatility.AverageTrueRange(
                highs, lows, closes, window=20
            ).average_true_range()
            atr_val = atr.iloc[-1]

            if has_nan(atr_val) or atr_val <= 0:
                if diag:
                    diag.reject("atr_zero")
                continue

            squeeze_active = self._detect_squeeze(closes, highs, lows)

            if not squeeze_active:
                if diag:
                    diag.reject("no_squeeze")
                continue

            breakout_threshold = config.BREAKOUT_ATR_MULT * atr_val

            prev_candle = candles[-2]
            prev_o = float(prev_candle.get("o", 0))
            prev_c = float(prev_candle.get("c", 0))
            if prev_o <= 0:
                if diag:
                    diag.reject("bad_candle_data")
                continue

            prev_move = prev_c - prev_o
            abs_move = abs(prev_move)

            if abs_move < breakout_threshold:
                if diag:
                    diag.reject("move_below_breakout")
                    diag.note_candidate(
                        coin, (abs_move / atr_val) * 20,
                        f"move={abs_move/atr_val:.1f}x ATR (need {config.BREAKOUT_ATR_MULT}x)"
                    )
                continue

            latest = candles[-1]
            lat_o = float(latest.get("o", 0))
            lat_c = float(latest.get("c", 0))
            continuation = (prev_move > 0 and lat_c > lat_o) or (
                prev_move < 0 and lat_c < lat_o
            )

            avg_vol = volumes.iloc[-22:-2].mean()  # the 20 bars before the breakout
            prev_vol = volumes.iloc[-2]
            vol_ratio = prev_vol / avg_vol if avg_vol > 0 else 1.0

            if vol_ratio < config.BREAKOUT_VOLUME_MULT:
                if diag:
                    diag.reject("volume_too_low")
                continue

            direction = "LONG" if prev_move > 0 else "SHORT"

            breakout_pts = min(30, (abs_move / atr_val - config.BREAKOUT_ATR_MULT) * 30)
            vol_pts = min(30, (vol_ratio - 1.0) * 30)
            squeeze_pts = 20.0
            continuation_pts = 20.0 if continuation else 0.0

            score = max(0, breakout_pts) + vol_pts + squeeze_pts + continuation_pts

            if diag:
                diag.note_candidate(
                    coin, score, f"{direction} breakout score={score:.0f}"
                )

            if score < config.STRATEGY_SCORE_MIN:
                if diag:
                    diag.reject("score_below_min")
                continue
            if score <= best_score:
                continue

            best_score = score
            confidence = "HIGH" if score >= 75 else "MEDIUM"

            best_signal = Signal(
                coin=coin,
                direction=direction,
                strategy="volatility_breakout",
                score=score,
                confidence=confidence,
                reason=(
                    f"Squeeze breakout {direction} | "
                    f"Move: {abs_move/atr_val:.1f}x ATR | "
                    f"Vol: {vol_ratio:.1f}x avg | "
                    f"{'Confirmed' if continuation else 'Unconfirmed'}"
                ),
                stop_loss_pct=0.025,
                take_profit_pct=0.050,
                trailing_stop_pct=0.020,
                bar_ts=bar_ts,
            )

        return best_signal

    def _detect_squeeze(
        self, closes: pd.Series, highs: pd.Series, lows: pd.Series
    ) -> bool:
        bb = ta.volatility.BollingerBands(closes, window=20, window_dev=2.0)
        bb_upper = bb.bollinger_hband()
        bb_lower = bb.bollinger_lband()
        bb_width = bb_upper - bb_lower

        kc = ta.volatility.KeltnerChannel(highs, lows, closes, window=20, window_atr=10)
        kc_upper = kc.keltner_channel_hband()
        kc_lower = kc.keltner_channel_lband()
        kc_width = kc_upper - kc_lower

        # Only bars before the breakout bar ([-2]) count as compression.
        squeeze_count = 0
        end = len(closes) - 2
        for i in range(max(0, end - 24), end):
            if bb_width.iloc[i] < kc_width.iloc[i]:
                squeeze_count += 1

        return squeeze_count >= config.BREAKOUT_SQUEEZE_BARS
