"""
Liquidation data aggregator.

Polls a LiquidationSource for recent liquidation events, then maintains rolling
per-coin / per-direction statistics used by the Liquidation Cascade v2
strategy.

Key computed metrics (per coin):
("hour" means the configured CASCADE_V2_WINDOW_MINUTES, 60 by default)
  - hour_long_usd       Total USD value of LONG positions liquidated in the window
  - hour_short_usd      Total USD value of SHORT positions liquidated in the window
  - recent_15m_usd      USD value liquidated in last 15 minutes (acceleration)
  - dominant_side       "Long", "Short", or None (which side is getting washed out)
  - imbalance_ratio     hour_long_usd / hour_short_usd (or inverse)
  - acceleration        recent_15m_usd / average 15 minutes of the window
  - last_event_time_ms  Newest event timestamp (for staleness check)
"""

import logging
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol

from hyperagent import config

logger = logging.getLogger(__name__)


@dataclass
class LiquidationEvent:
    """One liquidation, normalised across data providers."""

    coin: str
    time_ms: int
    notional_total: float  # USD value of the liquidation
    liq_dir: str           # "Long" (long position liquidated) or "Short"


class LiquidationSource(Protocol):
    """What a data provider must implement to power the cascade strategy.

    Return every event since start_time_ms, up to `limit`, in any order. If the
    provider caps responses below `limit`, page through them internally.

    Raise on failure. Never return [] for an outage: the aggregator would
    treat it as "no liquidations" and skip that time range for good.
    """

    async def get_recent_liquidations(
        self, *, min_notional_usd: float, limit: int, start_time_ms: int
    ) -> List[LiquidationEvent]: ...


@dataclass
class CoinLiquidationStats:
    """Rolling liquidation stats for one coin."""

    coin: str
    hour_long_usd: float = 0.0       # last 60 min, long side
    hour_short_usd: float = 0.0      # last 60 min, short side
    recent_15m_usd: float = 0.0      # last 15 min, dominant side only
    hour_event_count: int = 0        # number of events in last hour
    dominant_side: Optional[str] = None  # "Long" / "Short" / None
    imbalance_ratio: float = 1.0
    acceleration: float = 0.0
    last_event_time_ms: int = 0

    def threshold_usd(self) -> float:
        """Return the cascade-trigger USD threshold for this coin."""
        if self.coin == "BTC":
            return config.CASCADE_V2_THRESHOLD_BTC_USD
        if self.coin == "ETH":
            return config.CASCADE_V2_THRESHOLD_ETH_USD
        return config.CASCADE_V2_THRESHOLD_DEFAULT_USD


# Each poll re-reads this much of the previous range: providers index late.
_OVERLAP_MS = 2 * 60 * 1000
# How often to double the limit of a truncated request before giving up.
_MAX_LIMIT_DOUBLINGS = 5


class LiquidationAggregator:
    """
    Pulls liquidation events from a source and maintains rolling stats.

    A successful poll replaces everything stored since its start time, so
    re-read events are never counted twice. Event order does not matter.
    """

    def __init__(self, client: LiquidationSource):
        self.client = client
        self._events: List[LiquidationEvent] = []
        # We hold complete data for this range.
        self._covered_from_ms: int = 0
        self._last_poll_time_ms: int = 0

    async def poll(self, monitored_assets: List[str]) -> Dict[str, CoinLiquidationStats]:
        """
        Fetch new liquidation events and return updated stats per coin.

        Called periodically by whichever worker owns the source.
        Returns a dict keyed by coin name with latest CoinLiquidationStats.
        Raises if the source fails; the next poll then covers the same range.
        """
        now_ms = int(time.time() * 1000)
        window_start_ms = now_ms - (config.CASCADE_V2_WINDOW_MINUTES * 60 * 1000)

        # First poll, or the user widened the window: read all of it.
        if not self._last_poll_time_ms or window_start_ms < self._covered_from_ms:
            since_ms = window_start_ms
        else:
            since_ms = max(window_start_ms, self._last_poll_time_ms - _OVERLAP_MS)

        events = await self._fetch_since(since_ms)

        self._events = [
            ev for ev in self._events if window_start_ms <= ev.time_ms < since_ms
        ] + [ev for ev in events if ev.time_ms >= since_ms]
        self._covered_from_ms = window_start_ms
        self._last_poll_time_ms = now_ms

        return {coin: self._compute_stats(coin, now_ms) for coin in monitored_assets}

    async def _fetch_since(self, since_ms: int) -> List[LiquidationEvent]:
        """All events since `since_ms`. A full response may be truncated, and
        a partial window would distort the long/short balance."""
        limit = config.CASCADE_V2_FETCH_LIMIT
        for _ in range(_MAX_LIMIT_DOUBLINGS + 1):
            events = await self.client.get_recent_liquidations(
                min_notional_usd=config.CASCADE_V2_MIN_EVENT_USD,
                limit=limit,
                start_time_ms=since_ms,
            )
            if len(events) < limit:
                return events
            limit *= 2
        raise RuntimeError(f"Liquidation feed still truncated at {len(events)} events")

    def _compute_stats(self, coin: str, now_ms: int) -> CoinLiquidationStats:
        """Compute rolling stats for one coin."""
        events = [ev for ev in self._events if ev.coin == coin]
        if not events:
            return CoinLiquidationStats(coin=coin)

        # Recent-15min window for acceleration metric
        recent_cutoff_ms = now_ms - (15 * 60 * 1000)

        hour_long = 0.0
        hour_short = 0.0
        recent_long = 0.0
        recent_short = 0.0
        last_ts = 0

        for ev in events:
            if ev.liq_dir == "Long":
                hour_long += ev.notional_total
                if ev.time_ms >= recent_cutoff_ms:
                    recent_long += ev.notional_total
            elif ev.liq_dir == "Short":
                hour_short += ev.notional_total
                if ev.time_ms >= recent_cutoff_ms:
                    recent_short += ev.notional_total
            if ev.time_ms > last_ts:
                last_ts = ev.time_ms

        # Determine dominant side
        dominant = None
        if hour_long > hour_short and hour_long > 0:
            dominant = "Long"
        elif hour_short > hour_long and hour_short > 0:
            dominant = "Short"

        # Imbalance ratio: dominant / subdominant. To avoid division by zero
        # producing astronomical ratios when the opposite side is literally $0
        # (often due to sparse data on illiquid coins), floor the divisor at
        # 1% of dominant side. This caps max imbalance at 100x, which is still
        # extreme enough to be meaningful but not nonsensical.
        if dominant == "Long":
            imbalance = hour_long / max(hour_short, hour_long * 0.01, 1.0)
            recent_dominant = recent_long
        elif dominant == "Short":
            imbalance = hour_short / max(hour_long, hour_short * 0.01, 1.0)
            recent_dominant = recent_short
        else:
            imbalance = 1.0
            recent_dominant = 0.0

        # Acceleration: recent-15min vs the window's average 15 minutes
        hour_total = hour_long + hour_short
        quarter_avg = hour_total * 15 / config.CASCADE_V2_WINDOW_MINUTES
        acceleration = recent_dominant / quarter_avg if quarter_avg > 0 else 0.0

        return CoinLiquidationStats(
            coin=coin,
            hour_long_usd=hour_long,
            hour_short_usd=hour_short,
            recent_15m_usd=recent_dominant,
            hour_event_count=len(events),
            dominant_side=dominant,
            imbalance_ratio=imbalance,
            acceleration=acceleration,
            last_event_time_ms=last_ts,
        )
