"""
Funding Rate Carry strategy — research-calibrated funding rate arbitrage.

Trades against overcrowded positions to collect funding payments, but only
when |funding| >= FUNDING_THRESHOLD. Hyperliquid pays funding HOURLY, so
APR = rate * 24 * 365 (0.00008/h is ~70% APR).

  - Settlement window: enter within FUNDING_SETTLEMENT_WINDOW seconds before
    the next hourly payment
  - Trend filter: skip when a strong trend sustains extreme funding, or when
    the trend cannot be determined
  - Exit: funding drops below FUNDING_NORMALIZATION_EXIT or changes sign
  - Rates older than FUNDING_MAX_AGE_SEC trigger neither entries nor exits
"""

import logging
import time
from typing import Dict, Optional

import pandas as pd
import ta
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import ActivePosition, AgentState, Signal
from hyperagent.strategies.base import BaseStrategy, has_nan

logger = logging.getLogger(__name__)


class FundingSniperStrategy(BaseStrategy):

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    @property
    def name(self) -> str:
        return "Funding Carry"

    @property
    def description(self) -> str:
        return (
            "Collects funding payments by trading against overcrowded positions. "
            "Requires extreme hourly funding, settlement timing and a trend "
            "filter. Exits when funding normalises or changes sign."
        )

    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        best_signal: Optional[Signal] = None
        best_abs_rate: float = 0
        diag = self.tick
        unavailable = self.unavailable_coins(state)

        # Funding only settles hourly on Hyperliquid, so there's no point
        # running the full scan mid-hour. Surface this to the user as an
        # explicit blocker with countdown — otherwise the dashboard looks
        # identical to "strategy hung".
        now = time.time()
        seconds_into_hour = now % 3600
        seconds_to_next = 3600 - seconds_into_hour
        if seconds_to_next > config.FUNDING_SETTLEMENT_WINDOW:
            minutes_away = int(seconds_to_next / 60)
            if diag:
                diag.blocker = (
                    f"waiting for funding settlement window "
                    f"(~{minutes_away}m away, opens {config.FUNDING_SETTLEMENT_WINDOW // 60}m before next hour)"
                )
            return None

        rates = self._fresh_rates(state)
        if rates is None:
            if diag:
                diag.blocker = "funding rates missing or stale"
            return None

        for coin in config.MONITORED_ASSETS:
            funding = rates.get(coin, 0)
            price = state.prices.get(coin, 0)
            if not price:
                if diag:
                    diag.coins_skipped_no_data += 1
                continue
            if diag:
                diag.coins_evaluated += 1
                diag.note_candidate(
                    coin, min(100, abs(funding) * 100000), f"funding={funding:+.4%}"
                )

            if coin in unavailable:
                if diag:
                    diag.reject("unavailable")
                continue

            if abs(funding) < config.FUNDING_THRESHOLD:
                if diag:
                    diag.reject("funding_too_low")
                continue

            abs_rate = abs(funding)
            if abs_rate <= best_abs_rate:
                continue

            if funding > 0:
                direction = "SHORT"
            else:
                direction = "LONG"

            trend_ok = await self._check_trend_filter(coin, direction)
            if trend_ok is None:
                if diag:
                    diag.reject("candles_missing")
                continue
            if not trend_ok:
                if diag:
                    diag.reject("trend_against_carry")
                continue

            if abs_rate >= config.FUNDING_HIGH_THRESHOLD:
                confidence = "HIGH"
                score = min(95, 65 + abs_rate * 50000)
            else:
                confidence = "MEDIUM"
                score = min(75, 45 + abs_rate * 50000)

            if score < config.STRATEGY_SCORE_MIN:
                if diag:
                    diag.reject("score_below_min")
                continue

            annual_pct = abs_rate * 24 * 365 * 100

            best_abs_rate = abs_rate
            reason_side = "longs overcrowded" if funding > 0 else "shorts overcrowded"
            best_signal = Signal(
                coin=coin,
                direction=direction,
                strategy="funding_carry",
                score=score,
                confidence=confidence,
                reason=(
                    f"Funding: {funding:+.6f} ({reason_side}) | "
                    f"~{annual_pct:.0f}% APR carry"
                ),
                stop_loss_pct=0.020,
                take_profit_pct=None,
                trailing_stop_pct=0.015,
                position_size_usd=config.FUNDING_POSITION_SIZE,
            )

        return best_signal

    async def should_exit(
        self, position: ActivePosition, state: AgentState
    ) -> Optional[str]:
        funding = (self._fresh_rates(state) or {}).get(position.coin)
        if funding is None:
            return None
        # Positive funding is paid by longs to shorts.
        received = funding if position.side == "short" else -funding
        if received < 0:
            return f"funding flipped against us: {funding:+.4%}/h"
        if received < config.FUNDING_NORMALIZATION_EXIT:
            return (
                f"funding normalised: {funding:+.4%}/h "
                f"(exit below {config.FUNDING_NORMALIZATION_EXIT:.4%})"
            )
        return None

    @staticmethod
    def _fresh_rates(state: AgentState) -> Optional[Dict[str, float]]:
        """Current funding rates, or None if they are too old to act on."""
        if time.time() - state.funding_updated > config.FUNDING_MAX_AGE_SEC:
            return None
        return state.funding_rates

    async def _check_trend_filter(self, coin: str, direction: str) -> Optional[bool]:
        """False if a strong trend runs against `direction`, None if unknown."""
        # Wider tolerance on the slower timeframe.
        for interval, tolerance in (("1h", 0.015), ("4h", 0.03)):
            candles = await self.candle_cache.get(coin, interval, 50)
            if not candles:
                return None
            closes = pd.Series([float(c["c"]) for c in candles])
            ema21 = ta.trend.EMAIndicator(closes, window=21).ema_indicator().iloc[-1]
            if has_nan(ema21):
                return None
            price = closes.iloc[-1]
            if direction == "SHORT" and price > ema21 * (1 + tolerance):
                return False
            if direction == "LONG" and price < ema21 * (1 - tolerance):
                return False
        return True
