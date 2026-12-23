"""
Cointegration-based Pairs Mean Reversion strategy.

Computes log price ratio between correlated assets, fits a rolling
OLS hedge ratio, and trades z-score deviations. Market-neutral
(long one leg, short the other). Closes when z crosses back over
PAIRS_ZSCORE_EXIT or blows out past PAIRS_ZSCORE_STOP; the per-leg stop
(PAIRS_LEG_STOP_PCT) is for disasters only.

Research basis: sujith-kamme/statistical-arbitrage-crypto achieved
Sharpe 1.76, 72.2% win rate, -1.38% max DD. Academic backtests
(Quantpedia, 1962-2002): Sharpe 1.22, 11.16% annual.

Textbook parameters (QuantInsti) are entry z=2.0, exit z=0, stop z=3.5; see
config.PAIRS_* for the ones in use.
"""

import logging
import uuid
from typing import Optional, Tuple

import numpy as np
from hyperliquid.info import Info

from hyperagent import config
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.state import ActivePosition, AgentState, Signal
from hyperagent.strategies.base import BaseStrategy, has_nan

logger = logging.getLogger(__name__)

PAIRS = [
    ("BTC", "ETH"),
    ("SOL", "AVAX"),
]


class PairsReversionStrategy(BaseStrategy):

    def __init__(self, mainnet_info: Info, candle_cache=None):
        self.info = mainnet_info
        self.candle_cache = candle_cache or CandleCache(mainnet_info)

    @property
    def name(self) -> str:
        return "Pairs Reversion"

    @property
    def description(self) -> str:
        return (
            "Market-neutral pairs trading using z-score mean reversion on "
            "correlated assets (BTC/ETH, SOL/AVAX). Enters on divergence, "
            "exits on reversion, stops if the spread keeps widening."
        )

    async def generate_signal(self, state: AgentState) -> Optional[Signal]:
        best_signal: Optional[Signal] = None
        best_zscore: float = 0
        diag = self.tick
        unavailable = self.unavailable_coins(state)

        for coin_a, coin_b in PAIRS:
            price_a = state.prices.get(coin_a)
            price_b = state.prices.get(coin_b)
            if not price_a or not price_b:
                if diag:
                    diag.coins_skipped_no_data += 1
                continue
            if diag:
                diag.coins_evaluated += 1

            # Held coins keep a price after being disabled, so check the list.
            if unavailable & {coin_a, coin_b} or not (
                {coin_a, coin_b} <= set(config.MONITORED_ASSETS)
            ):
                if diag:
                    diag.reject("unavailable")
                continue

            try:
                z, corr, hedge_ratio, bar_ts = await self._compute_zscore(coin_a, coin_b)
            except Exception as e:
                logger.debug(f"Pairs calc failed for {coin_a}/{coin_b}: {e}")
                if diag:
                    diag.reject("zscore_calc_failed")
                continue

            if self.traded_on_bar(state, coin_a, bar_ts):
                if diag:
                    diag.reject("already_traded_bar")
                continue

            if diag:
                diag.note_candidate(
                    f"{coin_a}/{coin_b}", min(100, abs(z) * 25),
                    f"z={z:+.2f} corr={corr:.2f}"
                )

            if corr < config.PAIRS_MIN_CORRELATION:
                if diag:
                    diag.reject("correlation_too_low")
                continue

            # A long/short pair only offsets if the legs move together.
            if hedge_ratio <= 0:
                if diag:
                    diag.reject("hedge_ratio_not_positive")
                continue

            abs_z = abs(z)
            if abs_z < config.PAIRS_ZSCORE_ENTRY:
                if diag:
                    diag.reject("zscore_below_entry")
                continue

            if abs_z >= config.PAIRS_ZSCORE_STOP:
                if diag:
                    diag.reject("zscore_beyond_stop")
                continue

            if abs_z <= best_zscore:
                continue

            if z > 0:
                primary_coin = coin_a
                primary_dir = "SHORT"
                hedge_dir = "LONG"
            else:
                primary_coin = coin_a
                primary_dir = "LONG"
                hedge_dir = "SHORT"

            # 30 pts for reaching the entry z, up to 60 at the stop z.
            z_score_pts = 30 + 30 * (abs_z - config.PAIRS_ZSCORE_ENTRY) / (
                config.PAIRS_ZSCORE_STOP - config.PAIRS_ZSCORE_ENTRY
            )
            corr_pts = min(30, corr * 30)

            funding_a = state.funding_rates.get(coin_a, 0)
            funding_b = state.funding_rates.get(coin_b, 0)
            funding_pts = 0
            if primary_dir == "SHORT" and funding_a > 0:
                funding_pts += 5
            elif primary_dir == "LONG" and funding_a < 0:
                funding_pts += 5
            if hedge_dir == "SHORT" and funding_b > 0:
                funding_pts += 5
            elif hedge_dir == "LONG" and funding_b < 0:
                funding_pts += 5

            score = z_score_pts + corr_pts + funding_pts
            if score < config.STRATEGY_SCORE_MIN:
                if diag:
                    diag.reject("score_below_min")
                continue

            best_zscore = abs_z
            confidence = "HIGH" if score >= 75 else "MEDIUM"

            # pair_id ties both legs together. Risk manager uses this to
            # atomically close the sibling when either leg's stop fires.
            # 12-char hex is plenty unique for concurrent live trades.
            pair_id = f"pair-{uuid.uuid4().hex[:12]}"

            best_signal = Signal(
                coin=primary_coin,
                direction=primary_dir,
                strategy="pairs_reversion",
                score=score,
                confidence=confidence,
                reason=(
                    f"{coin_a}/{coin_b} z={z:+.2f} corr={corr:.2f} "
                    f"hedge_ratio={hedge_ratio:.4f} | "
                    f"{primary_dir} {coin_a} + {hedge_dir} {coin_b}"
                ),
                stop_loss_pct=config.PAIRS_LEG_STOP_PCT,
                take_profit_pct=config.PAIRS_LEG_STOP_PCT,
                trailing_stop_pct=config.PAIRS_LEG_STOP_PCT,
                position_size_usd=config.PAIRS_POSITION_SIZE_PER_LEG,
                hedge_coin=coin_b,
                hedge_direction=hedge_dir,
                hedge_ratio=hedge_ratio,
                pair_id=pair_id,
                bar_ts=bar_ts,
            )

        return best_signal

    async def should_exit(
        self, position: ActivePosition, state: AgentState
    ) -> Optional[str]:
        pair = next((p for p in PAIRS if position.coin in p), None)
        if pair is None:
            return None
        try:
            z, _, hedge_ratio, _ = await self._compute_zscore(*pair)
        except Exception as e:
            logger.debug(f"Pairs exit calc failed for {pair}: {e}")
            return None
        if hedge_ratio <= 0:
            # Not the spread we entered on, so its z says nothing about us.
            return None

        # z > 0 entries short the first leg and long the second. Orient z so
        # the entry side is positive whichever leg we were called on.
        entered_high = (position.side == "short") == (position.coin == pair[0])
        side_z = z if entered_high else -z
        if side_z >= config.PAIRS_ZSCORE_STOP:
            return f"spread blew out: z={z:+.2f} (stop {config.PAIRS_ZSCORE_STOP})"
        if side_z <= config.PAIRS_ZSCORE_EXIT:
            return f"spread reverted: z={z:+.2f} (exit {config.PAIRS_ZSCORE_EXIT})"
        return None

    async def _compute_zscore(
        self, coin_a: str, coin_b: str
    ) -> Tuple[float, float, float, int]:
        """(z, correlation, hedge ratio, open time of the last bar used).

        Raises ValueError when there is not enough data."""
        lookback = config.PAIRS_LOOKBACK_HOURS
        count = lookback + 2  # spare bars: an hour may end between the requests
        interval = config.PAIRS_CANDLE_INTERVAL
        # Join on bar time: comparing by index would silently shift one leg
        # if the other is a bar behind.
        by_time_a, by_time_b = [
            {c["t"]: float(c["c"]) for c in await self.candle_cache.get(coin, interval, count)}
            for coin in (coin_a, coin_b)
        ]
        times = sorted(by_time_a.keys() & by_time_b.keys())[-lookback:]
        if len(times) < lookback:
            raise ValueError(f"Insufficient candles: {len(times)}")

        y = np.log([by_time_a[t] for t in times])
        x = np.log([by_time_b[t] for t in times])

        # On returns, not price levels: two unrelated series that both drift
        # show a high level correlation.
        corr = float(np.corrcoef(np.diff(y), np.diff(x))[0, 1])

        x_mean = x.mean()
        y_mean = y.mean()
        hedge_ratio = float(
            np.sum((x - x_mean) * (y - y_mean)) / np.sum((x - x_mean) ** 2)
        )

        spread = y - hedge_ratio * x
        spread_mean = float(spread.mean())
        spread_std = float(spread.std())

        if spread_std < 1e-10:
            raise ValueError("Spread std too small")

        current_spread = float(spread[-1])
        z_score = (current_spread - spread_mean) / spread_std

        if has_nan(z_score, corr, hedge_ratio):
            raise ValueError("Undefined z-score or correlation")

        return z_score, corr, hedge_ratio, times[-1]
