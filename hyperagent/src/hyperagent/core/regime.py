"""
Regime detector — classifies each asset as trending, ranging, or squeeze.

Uses ADX(14) on closed 4h candles for trend detection and Bollinger Band
width percentile for squeeze detection. Also computes ATR(14) for dynamic
position sizing. "unknown" means no usable data: regime-gated strategies must
not enter on it.

Updated every REGIME_UPDATE_INTERVAL seconds (default 5 min).
"""

import asyncio
import logging
from typing import Tuple

import pandas as pd
import ta
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import AgentState

logger = logging.getLogger(__name__)


class RegimeDetector:

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    async def update(self, state: AgentState) -> None:
        for coin in config.MONITORED_ASSETS:
            try:
                regime, atr_value = await self._classify(coin)
                state.regime[coin] = regime
                if atr_value > 0:
                    state.atr[coin] = atr_value
                await asyncio.sleep(0.2)  # Stagger to avoid burst rate limit
            except Exception as e:
                logger.warning(f"Regime detection failed for {coin}: {e}")
                state.regime[coin] = "unknown"

    async def _classify(self, coin: str) -> Tuple[str, float]:
        candles = await self.candle_cache.get(
            coin, config.TREND_CANDLE_INTERVAL, config.TREND_CANDLE_COUNT
        )
        if not candles or len(candles) < 30:
            return "unknown", 0.0

        close = pd.Series([float(c["c"]) for c in candles])
        high = pd.Series([float(c["h"]) for c in candles])
        low = pd.Series([float(c["l"]) for c in candles])

        adx_ind = ta.trend.ADXIndicator(high, low, close, window=14)
        adx_val = adx_ind.adx().iloc[-1]

        atr_ind = ta.volatility.AverageTrueRange(high, low, close, window=14)
        atr_val = atr_ind.average_true_range().iloc[-1]

        bb = ta.volatility.BollingerBands(close, window=20, window_dev=2)
        bb_width = bb.bollinger_wband().dropna()
        current_bbw = bb_width.iloc[-1]
        if any(pd.isna(v) for v in (adx_val, atr_val, current_bbw)):
            return "unknown", 0.0
        bbw_percentile = (bb_width < current_bbw).sum() / len(bb_width) * 100

        if bbw_percentile < 20:
            regime = "squeeze"
        elif adx_val > config.REGIME_ADX_TRENDING:
            regime = "trending"
        elif adx_val < config.REGIME_ADX_RANGING:
            regime = "ranging"
        else:
            regime = "transitioning"

        return regime, float(atr_val)
