"""
Shared cache of CLOSED candles, to stay under Hyperliquid's rate limit.

A closed candle never changes, so a window stays valid until the next bar of
that interval closes. Then it is refetched.

get() fails closed: it returns [] when the latest closed bar is not available,
never an older window.

Workers call this from several threads, each running its own event loop, so the
locking is threading-based (an asyncio.Lock is bound to a single loop).
"""

import asyncio
import logging
import threading
import time
from typing import Dict, List, Tuple

from hyperliquid.info import Info

logger = logging.getLogger(__name__)


_INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}

# A bar counts as closed this long after its end, so its last trades and small
# clock differences with the exchange are settled.
_SETTLE_MS = 2_000

# Wait after a failed or incomplete fetch before asking for that window again.
_RETRY_SEC = 30
# Wait after a 429 before asking for any window again.
_RATE_LIMIT_SEC = 60


class CandleCache:

    def __init__(self, info: Info):
        self.info = info
        # key -> (count requested, closed candles)
        self._cache: Dict[Tuple[str, str], Tuple[int, List[dict]]] = {}
        self._locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._retry_at: Dict[Tuple[str, str], float] = {}
        self._rate_limited_until: float = 0.0

    async def get(
        self, coin: str, interval: str, count: int
    ) -> List[dict]:
        """Return the last `count` closed candles, oldest first (fewer only if
        the coin has less history), or [] if current data is unavailable."""
        cached = self._lookup((coin, interval), count)
        if cached is not None:
            return cached
        # The lock is held for the whole request, so take it off the event loop.
        return await asyncio.to_thread(self._refresh, coin, interval, count)

    def _lookup(self, key: Tuple[str, str], count: int) -> List[dict] | None:
        requested, candles = self._cache.get(key, (0, []))
        if requested < count or not candles:
            return None
        if candles[-1]["t"] < self._latest_closed_open_ms(key[1]):
            return None
        return candles[-count:]

    @staticmethod
    def _latest_closed_open_ms(interval: str) -> int:
        """Open time of the newest closed bar. HL bars align to the epoch."""
        interval_ms = _INTERVAL_MS[interval]
        now_ms = int(time.time() * 1000) - _SETTLE_MS
        return now_ms // interval_ms * interval_ms - interval_ms

    def _refresh(self, coin: str, interval: str, count: int) -> List[dict]:
        key = (coin, interval)
        with self._locks.setdefault(key, threading.Lock()):
            # Another thread may have fetched it while we waited for the lock.
            cached = self._lookup(key, count)
            if cached is not None:
                return cached

            now = time.time()
            if now < max(self._retry_at.get(key, 0.0), self._rate_limited_until):
                return []

            # Never shrink the window: callers share a key with other counts.
            count_to_fetch = max(count, self._cache.get(key, (0, []))[0])
            newest_ms = self._latest_closed_open_ms(interval)
            start_ms = newest_ms - (count_to_fetch - 1) * _INTERVAL_MS[interval]
            try:
                candles = self.info.candles_snapshot(
                    coin, interval, start_ms, int(now * 1000)
                )
                closed = [c for c in candles or [] if c["t"] <= newest_ms]
            except Exception as e:
                logger.warning(f"Candle fetch failed for {coin} {interval}: {e}")
                self._retry_at[key] = now + _RETRY_SEC
                if getattr(e, "status_code", None) == 429:
                    self._rate_limited_until = now + _RATE_LIMIT_SEC
                return []

            if not closed or closed[-1]["t"] < newest_ms:
                logger.warning(f"Latest closed {interval} candle missing for {coin}")
                self._retry_at[key] = now + _RETRY_SEC
                return []

            self._cache[key] = (count_to_fetch, closed)
            return closed[-count:]
