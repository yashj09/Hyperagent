"""
ADX Trend Follower strategy — CTA-style trend following.

Uses ADX(14) on 4h candles to confirm trend existence, +DI/-DI for
direction, EMA(21/55) for confirmation, and pullback-to-EMA for entry
timing. ATR-based dynamic stops. Uses closed candles only.
Exits when ADX falls below TREND_ADX_EXIT.

Research basis: CTA funds compounded 14.52% annually (1980-2010).
Trend following Sharpe: 0.3-0.7, spikes during crises.
"""

import logging
from typing import Optional

import pandas as pd
import ta
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import ActivePosition, AgentState, Signal
from hyperagent.strategies.base import BaseStrategy, has_nan

logger = logging.getLogger(__name__)


class TrendFollowerStrategy(BaseStrategy):

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    @property
    def name(self) -> str:
        return "Trend Follower"

    @property
    def description(self) -> str:
        return (
            "CTA-style trend following using ADX(14) to confirm trends, "
            "+DI/-DI for direction, EMA(21/55) for confirmation, and "
            "pullback-to-EMA entries. ATR-based dynamic stops."
        )

    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        best_signal: Optional[Signal] = None
        best_score: float = 0
        diag = self.tick  # Set by worker via begin_tick; may be None in tests.
        unavailable = self.unavailable_coins(state)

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

            # Regime gate: trend following requires a trend. Skip ranging/squeeze
            # markets where whipsaws dominate.
            regime = state.regime.get(coin, "unknown")
            if regime == "unknown":
                if diag:
                    diag.reject("regime_unknown")
                continue
            if regime in ("ranging", "squeeze"):
                if diag:
                    diag.reject("regime_not_trending")
                continue

            candles = await self._fetch_candles(coin)
            if len(candles) < max(60, 2 * config.TREND_ADX_PERIOD):
                if diag:
                    diag.reject("candles_missing")
                continue

            bar_ts = candles[-1]["t"]
            if self.traded_on_bar(state, coin, bar_ts):
                if diag:
                    diag.reject("already_traded_bar")
                continue

            close = pd.Series([float(c["c"]) for c in candles])
            high = pd.Series([float(c["h"]) for c in candles])
            low = pd.Series([float(c["l"]) for c in candles])

            adx_ind = ta.trend.ADXIndicator(
                high, low, close, window=config.TREND_ADX_PERIOD
            )
            adx_val = adx_ind.adx().iloc[-1]
            plus_di = adx_ind.adx_pos().iloc[-1]
            minus_di = adx_ind.adx_neg().iloc[-1]

            if adx_val < config.TREND_ADX_THRESHOLD:
                if diag:
                    diag.reject("adx_below_threshold")
                    diag.note_candidate(
                        coin, adx_val, f"ADX={adx_val:.1f}<{config.TREND_ADX_THRESHOLD}"
                    )
                continue

            ema_fast = ta.trend.EMAIndicator(
                close, window=config.TREND_EMA_FAST
            ).ema_indicator()
            ema_slow = ta.trend.EMAIndicator(
                close, window=config.TREND_EMA_SLOW
            ).ema_indicator()
            ema_fast_val = ema_fast.iloc[-1]
            ema_slow_val = ema_slow.iloc[-1]

            atr_ind = ta.volatility.AverageTrueRange(high, low, close, window=14)
            atr_val = atr_ind.average_true_range().iloc[-1]

            if has_nan(adx_val, plus_di, minus_di, ema_fast_val, ema_slow_val, atr_val):
                if diag:
                    diag.reject("candles_missing")
                continue

            if atr_val <= 0:
                if diag:
                    diag.reject("atr_zero")
                continue

            if plus_di > minus_di and ema_fast_val > ema_slow_val:
                direction = "LONG"
            elif minus_di > plus_di and ema_fast_val < ema_slow_val:
                direction = "SHORT"
            else:
                if diag:
                    diag.reject("di_ema_disagree")
                continue

            pullback_dist = abs(price - ema_fast_val)
            max_pullback = config.TREND_PULLBACK_ATR_MULT * atr_val
            if pullback_dist > max_pullback:
                if diag:
                    diag.reject("pullback_too_far")
                continue

            funding = state.funding_rates.get(coin, 0)
            if direction == "LONG" and funding < -0.0003:
                if diag:
                    diag.reject("funding_against")
                continue
            if direction == "SHORT" and funding > 0.0003:
                if diag:
                    diag.reject("funding_against")
                continue

            # Score components sum to 100. Earlier formula assumed ADX>=25
            # and gave 0-40 pts only above that floor; with threshold now 14,
            # legitimate trends at ADX=14-20 scored almost nothing. Rebased
            # so crossing the threshold earns a reasonable baseline (10 pts)
            # and ADX=40+ maxes out at 40.
            adx_val_clamped = max(config.TREND_ADX_THRESHOLD, min(adx_val, 50))
            adx_score = 10 + (adx_val_clamped - config.TREND_ADX_THRESHOLD) / (
                50 - config.TREND_ADX_THRESHOLD
            ) * 30
            # DI diff scales linearly — typical crypto diffs are 5-20, not 30+.
            # Old /30 cap meant you needed a 30-point spread for full credit
            # which rarely happens. /15 so a 15-pt diff earns full 30 pts.
            di_score = min(30, abs(plus_di - minus_di) / 15 * 30)
            ema_score = 15.0
            pullback_score = 15.0 * (1 - pullback_dist / max_pullback) if max_pullback > 0 else 0

            score = adx_score + di_score + ema_score + pullback_score

            if diag:
                diag.note_candidate(
                    coin, score, f"{direction} ADX={adx_val:.0f} score={score:.0f}"
                )

            if score < config.STRATEGY_SCORE_MIN:
                if diag:
                    diag.reject("score_below_min")
                continue
            if score <= best_score:
                continue

            best_score = score
            confidence = "HIGH" if score >= 75 else "MEDIUM"

            stop_pct = config.TREND_STOP_ATR_MULT * atr_val / price
            tp_pct = config.TREND_TP_ATR_MULT * atr_val / price
            trail_pct = config.TREND_TRAIL_ATR_MULT * atr_val / price

            best_signal = Signal(
                coin=coin,
                direction=direction,
                strategy="trend_follower",
                score=score,
                confidence=confidence,
                reason=(
                    f"ADX={adx_val:.1f} +DI={plus_di:.1f} -DI={minus_di:.1f} | "
                    f"EMA{config.TREND_EMA_FAST}{'>' if ema_fast_val > ema_slow_val else '<'}EMA{config.TREND_EMA_SLOW} | "
                    f"Pullback {pullback_dist/atr_val:.1f}x ATR"
                ),
                stop_loss_pct=stop_pct,
                take_profit_pct=tp_pct,
                trailing_stop_pct=trail_pct,
                bar_ts=bar_ts,
            )

        return best_signal

    async def should_exit(
        self, position: ActivePosition, state: AgentState
    ) -> Optional[str]:
        candles = await self._fetch_candles(position.coin)
        if len(candles) < max(60, 2 * config.TREND_ADX_PERIOD):
            return None
        adx_val = ta.trend.ADXIndicator(
            pd.Series([float(c["h"]) for c in candles]),
            pd.Series([float(c["l"]) for c in candles]),
            pd.Series([float(c["c"]) for c in candles]),
            window=config.TREND_ADX_PERIOD,
        ).adx().iloc[-1]
        if adx_val < config.TREND_ADX_EXIT:
            return f"trend faded: ADX={adx_val:.1f} < {config.TREND_ADX_EXIT}"
        return None

    async def _fetch_candles(self, coin: str) -> list:
        # EMA/ADX need about 3x their period before the arbitrary starting
        # value stops mattering.
        count = max(
            config.TREND_CANDLE_COUNT,
            3 * max(config.TREND_EMA_SLOW, config.TREND_ADX_PERIOD),
        )
        return await self.candle_cache.get(coin, config.TREND_CANDLE_INTERVAL, count)
