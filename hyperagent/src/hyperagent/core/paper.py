"""Paper exchange client: real mainnet market data, simulated execution & accounting.

Matches HyperLiquidClient's public interface and semantics so app.py and
risk.py operate identically in paper mode. Never creates an SDK Exchange,
never loads a private key, never signs, and never calls /exchange.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, IO, List, Optional, Tuple

from hyperliquid.utils import constants as hl_constants
from hyperliquid.utils.error import ClientError

from hyperagent import config
from hyperagent.core.client import (
    EXIT_SLIPPAGE_PCT,
    TAKER_FEE_RATE,
    TRIGGER_SLIPPAGE_PCT,
    ExchangeUnavailable,
    HyperLiquidClient,
    TradeResult,
    _failed,
    _filled,
)
from hyperagent.core.store import atomic_write, lock_state, paper_account_path

logger = logging.getLogger(__name__)

MIN_ORDER_NOTIONAL_USD = 10.0
HOUR_MS = 3_600_000
SIZE_EPS = 1e-9
# Normal account sync runs every 30s (ACCOUNT_SYNC_INTERVAL in app.py).
# Anything beyond 90s (3x sync interval) while positions are open indicates
# a sleep or network outage and triggers the same candle/funding catch-up as
# after a restart, without ever firing during normal operation.
LIVE_GAP_CATCH_UP_MS = 90_000
# Exponential backoff bounds for unpublished/failing funding history retries,
# and maximum age before giving up on a funding hour that never appears.
FUNDING_RETRY_MIN_SEC = 5.0
FUNDING_RETRY_MAX_SEC = 300.0
FUNDING_GIVE_UP_MS = 24 * HOUR_MS
# Realistic adverse slippage applied to candle-based downtime liquidations
# when no historical L2 order book is available.
DOWNTIME_LIQ_SLIPPAGE_PCT = 0.005

_CANDLE_INTERVALS: List[Tuple[str, int]] = [
    ("1m", 60_000),
    ("5m", 300_000),
    ("15m", 900_000),
    ("1h", 3_600_000),
    ("4h", 14_400_000),
    ("1d", 86_400_000),
]
# Hyperliquid candleSnapshot returns at most ~5000 bars per call.
_MAX_BARS_PER_INTERVAL = 4500


def is_valid_price(price: float, sz_decimals: int) -> bool:
    """Hyperliquid perp tick rule: integer, or <=5 sig figs and <= 6 - szDecimals decimals."""
    if not (math.isfinite(price) and price > 0):
        return False
    d = Decimal(f"{price:.10f}").normalize()
    if d <= 0:
        return False
    if d == d.to_integral_value():
        return True
    return len(d.as_tuple().digits) <= 5 and -d.as_tuple().exponent <= 6 - sz_decimals


def is_valid_size(size: float, sz_decimals: int) -> bool:
    if not (math.isfinite(size) and size > 0):
        return False
    return abs(round(size, sz_decimals) - size) <= 1e-10


def _round_lot_down(size: float, sz_decimals: int) -> float:
    lots = 10 ** sz_decimals
    return math.floor(size * lots + 1e-9) / lots


def walk_order_book(
    book: dict,
    is_buy: bool,
    size: float,
    limit_px: float,
    sz_decimals: int,
) -> Tuple[float, float, Optional[float]]:
    """Walk an l2Book snapshot level by level up to limit_px.

    Returns (filled_size, total_notional, spread_usd_or_None).
    """
    levels = book.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        raise ExchangeUnavailable("malformed l2Book")
    bids, asks = levels[0] or [], levels[1] or []

    spread: Optional[float] = None
    if bids and asks:
        try:
            spread = float(asks[0]["px"]) - float(bids[0]["px"])
        except (KeyError, TypeError, ValueError):
            spread = None

    book_side = asks if is_buy else bids
    if not book_side:
        return 0.0, 0.0, spread

    remaining = size
    filled = 0.0
    notional = 0.0
    for lvl in book_side:
        try:
            px = float(lvl["px"])
            avail = float(lvl["sz"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed l2Book level: {exc!r}") from exc
        if px <= 0 or avail <= 0:
            continue
        if is_buy and px > limit_px + 1e-12:
            break
        if (not is_buy) and px < limit_px - 1e-12:
            break
        take = _round_lot_down(min(remaining, avail), sz_decimals)
        if take <= 0:
            continue
        filled = round(filled + take, sz_decimals)
        notional += take * px
        remaining = round(remaining - take, sz_decimals)
        if remaining <= 1e-12:
            break

    return filled, notional, spread


class PaperClient(HyperLiquidClient):
    """Simulated Hyperliquid exchange backed by live mainnet read-only Info."""

    def __init__(
        self,
        account_path: Optional[Path] = None,
        starting_balance: Optional[float] = None,
        info: Any = None,
        account_lock: Optional[IO] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        monotonic_fn: Optional[Callable[[], float]] = None,
    ):
        # Intentionally do NOT call HyperLiquidClient.__init__: paper mode
        # must never load a private key or construct an SDK Exchange.
        self._owns_lock = False
        self._account_lock = None
        self.exchange = None
        self.address = "paper"

        self._clock = clock_fn or time.time
        self._monotonic = monotonic_fn or time.monotonic

        if info is not None:
            self.info = info
        else:
            import requests
            session = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
            session.mount("https://", adapter)
            self.info = self._init_info_with_retries(
                hl_constants.MAINNET_API_URL, session, max_retries=3
            )
        # Reuse mainnet Info for metadata, tick/lot formatting and prices.
        self.account_info = self.info

        self._universe: Dict[str, dict] = {}
        self._universe_expires: float = 0.0
        self._leverage: Dict[str, int] = {}
        self._account_mode: str = "paper"
        self._account_mode_expires: float = 0.0
        self._rate_limited_until: float = 0.0
        self.clock_offset: Optional[float] = 0.0

        self.account_path = Path(account_path) if account_path is not None else paper_account_path()
        self._owns_lock = account_lock is None
        if account_lock is not None:
            self._account_lock = account_lock
        else:
            acquired = lock_state(self.account_path)
            if acquired is None:
                raise RuntimeError(
                    f"Paper account {self.account_path} is already locked by another process."
                )
            self._account_lock = acquired

        self._lock = threading.RLock()
        self._mids_cache: Tuple[float, Dict[str, float]] = (0.0, {})
        self._meta_cache: Tuple[float, Any] = (0.0, None)
        self._request_log: List[Tuple[float, str, int]] = []
        self.catch_up_notes: List[str] = []
        self._caught_up: bool = False
        self._catch_up_retry_at: float = 0.0
        self._catch_up_backoff: float = 15.0
        self._funding_retry_at: float = 0.0
        self._funding_backoff: float = FUNDING_RETRY_MIN_SEC
        self._last_saved_active_ms: int = 0

        # Persistent account state (loaded or initialized)
        self.starting_balance: float = 0.0
        self._cash: float = 0.0
        self._positions: Dict[str, dict] = {}  # coin -> {szi, entry_px, leverage, opened_at_ms}
        self._open_orders: List[dict] = []
        self._order_log: Dict[str, dict] = {}
        self._fills: List[dict] = []
        self._funding_payments: List[dict] = []
        self._applied_funding_hours: set[str] = set()
        self._pending_funding: Dict[str, dict] = {}
        self._abandoned_funding: List[dict] = []
        self._last_mark_prices: Dict[str, float] = {}
        self._last_oracle_prices: Dict[str, float] = {}
        self._last_active_ms: int = 0
        self._next_oid: int = 1
        self._next_tid: int = 1

        self._load_or_init_account(starting_balance)

    def close(self) -> None:
        """Flush already-verified active timestamp (never advancing across
        unchecked time) and release the account lock."""
        if self._account_lock is not None and self._caught_up:
            try:
                with self._lock:
                    if self._last_active_ms > self._last_saved_active_ms:
                        self._save_account()
            except Exception:
                pass
        if self._owns_lock and self._account_lock is not None:
            try:
                self._account_lock.close()
            except OSError:
                pass
            self._account_lock = None

    def __enter__(self) -> "PaperClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Account persistence
    # ------------------------------------------------------------------

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    def _load_or_init_account(self, starting_balance: Optional[float]) -> None:
        if self.account_path.is_file():
            raw = json.loads(self.account_path.read_text(encoding="utf-8"))
            self.starting_balance = float(raw["starting_balance"])
            self._cash = float(raw["cash"])
            self._positions = {
                c: {
                    "szi": float(p["szi"]),
                    "entry_px": float(p["entry_px"]),
                    "leverage": int(p.get("leverage", config.MAX_LEVERAGE)),
                    "opened_at_ms": int(p.get("opened_at_ms", 0)),
                }
                for c, p in (raw.get("positions") or {}).items()
                if abs(float(p.get("szi", 0.0))) > SIZE_EPS
            }
            self._open_orders = list(raw.get("open_orders") or [])
            self._order_log = dict(raw.get("order_log") or {})
            self._fills = list(raw.get("fills") or [])
            self._funding_payments = list(raw.get("funding_payments") or [])
            self._applied_funding_hours = set(raw.get("applied_funding_hours") or [])
            self._pending_funding = {
                str(k): {
                    "coin": str(v["coin"]),
                    "hour_ms": int(v["hour_ms"]),
                    "szi": float(v["szi"]),
                    "oracle_px": float(v["oracle_px"]),
                    "captured_at_ms": int(v.get("captured_at_ms", 0)),
                }
                for k, v in (raw.get("pending_funding") or {}).items()
            }
            self._abandoned_funding = list(raw.get("abandoned_funding") or [])
            self._leverage = {k: int(v) for k, v in (raw.get("leverage") or {}).items()}
            self._last_mark_prices = {
                k: float(v) for k, v in (raw.get("last_mark_prices") or {}).items()
            }
            self._last_oracle_prices = {
                k: float(v) for k, v in (raw.get("last_oracle_prices") or {}).items()
            }
            self._last_active_ms = int(raw.get("last_active_ms", 0))
            self._last_saved_active_ms = self._last_active_ms
            self._next_oid = int(raw.get("next_oid", 1))
            self._next_tid = int(raw.get("next_tid", 1))
            return

        bal = config.PAPER_BALANCE if starting_balance is None else float(starting_balance)
        if not (math.isfinite(bal) and bal > 0):
            raise ValueError(f"HYPERAGENT_PAPER_BALANCE must be positive, got {bal!r}")
        self.starting_balance = bal
        self._cash = bal
        self._last_active_ms = self._now_ms()
        self._caught_up = True
        self._save_account()

    def _save_account(self) -> None:
        data = {
            "version": 1,
            "starting_balance": self.starting_balance,
            "cash": self._cash,
            "positions": self._positions,
            "open_orders": self._open_orders,
            "order_log": self._order_log,
            "fills": self._fills,
            "funding_payments": self._funding_payments,
            "applied_funding_hours": sorted(self._applied_funding_hours),
            "pending_funding": self._pending_funding,
            "abandoned_funding": self._abandoned_funding,
            "leverage": self._leverage,
            "last_mark_prices": self._last_mark_prices,
            "last_oracle_prices": self._last_oracle_prices,
            "last_active_ms": self._last_active_ms,
            "next_oid": self._next_oid,
            "next_tid": self._next_tid,
        }
        atomic_write(self.account_path, json.dumps(data, indent=None))
        self._last_saved_active_ms = self._last_active_ms

    # ------------------------------------------------------------------
    # Request-weight accounting and cached market data
    # ------------------------------------------------------------------

    def _note_weight(self, endpoint: str, weight: int) -> None:
        now = self._monotonic()
        self._request_log.append((now, endpoint, weight))
        # Keep the last 15 minutes for inspection.
        cutoff = now - 900
        if len(self._request_log) > 2000:
            self._request_log = [r for r in self._request_log if r[0] >= cutoff]

    def recent_weight_per_min(self, window_sec: float = 60.0) -> float:
        now = self._monotonic()
        cutoff = now - window_sec
        total = sum(w for ts, _, w in self._request_log if ts >= cutoff)
        return total * (60.0 / window_sec)

    def _is_rate_limited(self) -> bool:
        return self._monotonic() < self._rate_limited_until

    def _note_rate_limit(self, seconds: float = 60.0) -> None:
        self._rate_limited_until = max(
            self._rate_limited_until, self._monotonic() + seconds
        )

    def _load_universe(self) -> Dict[str, dict]:
        if self._universe and self._monotonic() < self._universe_expires:
            return self._universe
        try:
            meta = self.info.meta()
            self._note_weight("meta", 20)
            universe = {asset["name"]: asset for asset in meta["universe"]}
            if not universe:
                raise ValueError("empty universe")
            if hasattr(self.info, "set_perp_meta"):
                self.info.set_perp_meta(meta, 0)
            self._universe = universe
            self._universe_expires = self._monotonic() + 3600
        except Exception as exc:
            if not self._universe:
                raise ExchangeUnavailable(f"metadata unavailable: {str(exc)[:120]}") from exc
            logger.warning("Metadata refresh failed, keeping the old copy: %s", exc)
            self._universe_expires = self._monotonic() + 60
        return self._universe

    def _fetch_all_mids_cached(self, max_age: float = 2.5) -> Dict[str, float]:
        now = self._monotonic()
        cached_at, cached = self._mids_cache
        if cached and (now - cached_at) < max_age:
            return dict(cached)
        raw = self.info.all_mids()
        self._note_weight("allMids", 2)
        mids = {k: float(v) for k, v in raw.items()}
        self._mids_cache = (self._monotonic(), mids)
        return dict(mids)

    def _apply_meta_ctxs_response(self, raw: Any) -> None:
        self._meta_cache = (self._monotonic(), raw)
        try:
            meta, ctxs = raw[0], raw[1]
            universe = {asset["name"]: asset for asset in meta["universe"]}
            if universe:
                if hasattr(self.info, "set_perp_meta"):
                    self.info.set_perp_meta(meta, 0)
                self._universe = universe
                self._universe_expires = self._monotonic() + 3600
            with self._lock:
                for asset, ctx in zip(meta["universe"], ctxs):
                    name = asset["name"]
                    if ctx.get("markPx"):
                        self._last_mark_prices[name] = float(ctx["markPx"])
                    if ctx.get("oraclePx"):
                        self._last_oracle_prices[name] = float(ctx["oraclePx"])
        except (KeyError, IndexError, TypeError, ValueError):
            pass

    def _fetch_meta_ctxs_cached(self, max_age: Optional[float] = None) -> Any:
        if max_age is None:
            max_age = 15.0 if self._positions else 55.0
        now = self._monotonic()
        cached_at, cached = self._meta_cache
        if cached is not None and (now - cached_at) < max_age:
            return cached
        raw = self.info.meta_and_asset_ctxs()
        self._note_weight("metaAndAssetCtxs", 20)
        self._apply_meta_ctxs_response(raw)
        return raw

    def _fetch_l2_book(self, coin: str) -> dict:
        asked = self._clock()
        book = self.info.l2_snapshot(coin)
        answered = self._clock()
        self._note_weight("l2Book", 2)
        if not isinstance(book, dict) or "levels" not in book:
            raise ExchangeUnavailable(f"malformed l2Book for {coin}")
        if "time" in book and book["time"] is not None:
            try:
                server_now = float(book["time"]) / 1000.0
                self.clock_offset = max(asked - server_now, min(0.0, answered - server_now))
            except (TypeError, ValueError):
                pass
        return book

    def _fetch_funding_history(
        self, coin: str, start_ms: int, end_ms: int
    ) -> List[dict]:
        out: List[dict] = []
        since = int(start_ms)
        while since <= end_ms:
            page = self.info.funding_history(coin, since, int(end_ms))
            self._note_weight("fundingHistory", 20 + len(page or []) // 20)
            if not page:
                break
            out.extend(page)
            last = max(int(e["time"]) for e in page)
            if len(page) < 500 or last <= since:
                break
            since = last + 1
        return out

    @staticmethod
    def _is_permanent_coin_error(exc: BaseException) -> bool:
        """True for non-429 4xx errors indicating the coin/request cannot be served."""
        if isinstance(exc, ClientError) and exc.status_code in (400, 404, 422):
            return True
        return False

    def _coin_is_delisted_or_missing(self, coin: str) -> bool:
        try:
            universe = self._load_universe()
        except Exception:
            return False
        asset = universe.get(coin)
        return asset is None or bool(asset.get("isDelisted"))

    def _fetch_candles_for_gap(
        self, coin: str, start_ms: int, end_ms: int
    ) -> Tuple[str, List[dict]]:
        """Fetch candles covering [start_ms, end_ms], starting with 1m and
        falling back to coarser intervals only when the exchange responds cleanly
        with empty or incomplete data. Transient fetch errors raise
        ExchangeUnavailable so catch-up fails closed and retries."""
        gap_ms = max(0, end_ms - start_ms)
        best_partial: Optional[Tuple[str, List[dict]]] = None
        for interval, step_ms in _CANDLE_INTERVALS:
            # Skip intervals whose 5000-bar cap cannot cover the gap.
            if gap_ms > step_ms * _MAX_BARS_PER_INTERVAL and interval != _CANDLE_INTERVALS[-1][0]:
                continue
            try:
                candles = self.info.candles_snapshot(
                    coin, interval, int(start_ms), int(end_ms)
                )
                self._note_weight("candleSnapshot", 20 + len(candles or []) // 60)
            except Exception as exc:
                if self._is_permanent_coin_error(exc) or self._coin_is_delisted_or_missing(coin):
                    msg = (
                        f"[PAPER] Downtime catch-up for {coin}: exchange permanently "
                        f"rejected {interval} candles ({str(exc)[:80]}); skipping candle replay"
                    )
                    logger.warning(msg)
                    self.catch_up_notes.append(msg)
                    return "none", []
                raise ExchangeUnavailable(
                    f"downtime {interval} candles failed for {coin}: {str(exc)[:120]}"
                ) from exc
            if candles:
                ordered = sorted(candles, key=lambda c: int(c["t"]))
                if best_partial is None or int(ordered[0]["t"]) < int(best_partial[1][0]["t"]):
                    best_partial = (interval, ordered)
                # Verify coverage of the gap start (within 2 bars of the requested start).
                covers_start = int(ordered[0]["t"]) <= start_ms + 2 * step_ms
                if covers_start:
                    if interval != "1m":
                        msg = (
                            f"[PAPER] Downtime catch-up for {coin}: 1m candles unavailable "
                            f"for gap, using {interval} candles ({len(ordered)} bars)"
                        )
                        logger.warning(msg)
                        self.catch_up_notes.append(msg)
                    return interval, ordered
        if best_partial is not None:
            interval, ordered = best_partial
            if interval != "1m":
                msg = (
                    f"[PAPER] Downtime catch-up for {coin}: 1m candles unavailable "
                    f"for gap, using {interval} candles ({len(ordered)} bars)"
                )
                logger.warning(msg)
                self.catch_up_notes.append(msg)
            return interval, ordered
        msg = (
            f"[PAPER] Downtime catch-up for {coin}: exchange returned no candles across "
            "all intervals (coin may be delisted or have no history); skipping candle replay"
        )
        logger.warning(msg)
        self.catch_up_notes.append(msg)
        return "none", []

    async def get_prices(self) -> Dict[str, float]:
        if self._is_rate_limited():
            return {}
        try:
            return await asyncio.to_thread(self._fetch_all_mids_cached)
        except Exception as exc:
            if self._is_429(exc):
                self._note_rate_limit(60.0)
                raise RuntimeError("HL rate-limited (429) — backing off 60s") from None
            raise

    async def get_meta_and_asset_ctxs(self) -> dict:
        if self._is_rate_limited():
            return {}
        try:
            return await asyncio.to_thread(self._fetch_meta_ctxs_cached)
        except Exception as exc:
            if self._is_429(exc):
                self._note_rate_limit(60.0)
                return {}
            raise

    async def get_exchange_prices(self) -> Dict[str, float]:
        try:
            return await asyncio.to_thread(self._fetch_all_mids_cached)
        except Exception as exc:
            raise ExchangeUnavailable(f"exchange prices failed: {str(exc)[:120]}") from exc

    # ------------------------------------------------------------------
    # Margin, Equity & Leverage helpers (must hold self._lock)
    # ------------------------------------------------------------------

    def _coin_asset(self, coin: str) -> dict:
        asset = self._load_universe().get(coin)
        if asset is None or asset.get("isDelisted"):
            raise ValueError(f"{coin} is not tradeable on the trading network")
        return asset

    def _applied_leverage(self, coin: str) -> int:
        asset = self._coin_asset(coin)
        lev = max(1, min(int(config.MAX_LEVERAGE), int(asset["maxLeverage"])))
        self._leverage[coin] = lev
        return lev

    def _max_leverage(self, coin: str) -> int:
        asset = self._universe.get(coin)
        if asset is None:
            try:
                asset = self._load_universe().get(coin)
            except Exception:
                asset = None
        if asset and asset.get("maxLeverage"):
            return max(1, int(asset["maxLeverage"]))
        return max(1, int(config.MAX_LEVERAGE))

    def _mark_price_for(self, coin: str, mark_prices: Dict[str, float]) -> float:
        px = mark_prices.get(coin) or self._last_mark_prices.get(coin)
        if px and px > 0:
            return px
        pos = self._positions.get(coin)
        if pos and pos["entry_px"] > 0:
            return float(pos["entry_px"])
        return 0.0

    def _compute_equity_unlocked(self, mark_prices: Dict[str, float]) -> float:
        unrealized = 0.0
        for coin, pos in self._positions.items():
            mpx = self._mark_price_for(coin, mark_prices)
            unrealized += (mpx - pos["entry_px"]) * pos["szi"]
        return self._cash + unrealized

    def _compute_initial_margin_unlocked(self, mark_prices: Dict[str, float]) -> float:
        total = 0.0
        for coin, pos in self._positions.items():
            mpx = self._mark_price_for(coin, mark_prices)
            lev = max(1, int(pos.get("leverage") or self._leverage.get(coin) or config.MAX_LEVERAGE))
            total += abs(pos["szi"]) * mpx / lev
        return total

    def _compute_maintenance_margin_unlocked(self, mark_prices: Dict[str, float]) -> float:
        """Half of initial margin at the coin's maximum leverage."""
        total = 0.0
        for coin, pos in self._positions.items():
            mpx = self._mark_price_for(coin, mark_prices)
            max_lev = self._max_leverage(coin)
            total += abs(pos["szi"]) * mpx / (2.0 * max_lev)
        return total

    # ------------------------------------------------------------------
    # Fill & accounting primitives (must hold self._lock)
    # ------------------------------------------------------------------

    def _apply_fill_unlocked(
        self,
        coin: str,
        is_buy: bool,
        size: float,
        price: float,
        *,
        oid: int,
        cloid: Optional[str] = None,
        now_ms: Optional[int] = None,
        leverage: Optional[int] = None,
        reason: str = "order",
        liquidation_penalty: float = 0.0,
    ) -> dict:
        ts_ms = self._now_ms() if now_ms is None else int(now_ms)
        existing = self._positions.get(coin)
        start_szi = existing["szi"] if existing else 0.0
        entry_px = existing["entry_px"] if existing else 0.0
        pos_lev = leverage or (existing["leverage"] if existing else self._leverage.get(coin, config.MAX_LEVERAGE))

        signed = size if is_buy else -size
        end_szi = round(start_szi + signed, 8)
        closed = min(size, abs(start_szi)) if start_szi * signed < 0 else 0.0
        closed_pnl = 0.0
        if closed > 0:
            closed_pnl = (price - entry_px) * closed * (1.0 if start_szi > 0 else -1.0)

        fee = price * size * TAKER_FEE_RATE
        self._cash += closed_pnl - fee - liquidation_penalty

        if abs(end_szi) <= SIZE_EPS:
            self._positions.pop(coin, None)
        elif closed == 0:
            new_entry = (abs(start_szi) * entry_px + size * price) / abs(end_szi)
            opened_ms = existing["opened_at_ms"] if existing else ts_ms
            self._positions[coin] = {
                "szi": end_szi,
                "entry_px": new_entry,
                "leverage": pos_lev,
                "opened_at_ms": opened_ms,
            }
        elif start_szi * end_szi < 0:
            self._positions[coin] = {
                "szi": end_szi,
                "entry_px": price,
                "leverage": pos_lev,
                "opened_at_ms": ts_ms,
            }
        else:
            self._positions[coin] = {
                "szi": end_szi,
                "entry_px": entry_px,
                "leverage": pos_lev,
                "opened_at_ms": existing["opened_at_ms"] if existing else ts_ms,
            }

        tid = self._next_tid
        self._next_tid += 1
        fill = {
            "coin": coin,
            "px": str(price),
            "sz": str(size),
            "side": "B" if is_buy else "A",
            "time": ts_ms,
            "tid": tid,
            "startPosition": str(start_szi),
            "closedPnl": str(closed_pnl),
            "fee": str(fee),
            "oid": oid,
            "cloid": cloid,
            "liquidation_penalty": str(liquidation_penalty),
            "reason": reason,
        }
        self._fills.append(fill)
        return fill

    def _log_order_unlocked(
        self,
        oid: int,
        coin: str,
        is_buy: bool,
        orig_sz: float,
        remaining_sz: float,
        status: str,
        cloid: Optional[str] = None,
        now_ms: Optional[int] = None,
    ) -> None:
        ts_ms = self._now_ms() if now_ms is None else int(now_ms)
        entry = {
            "order": {
                "coin": coin,
                "side": "B" if is_buy else "A",
                "sz": str(max(0.0, round(remaining_sz, 8))),
                "origSz": str(orig_sz),
                "oid": oid,
                "cloid": cloid,
                "timestamp": ts_ms,
            },
            "status": status,
            "statusTimestamp": ts_ms,
        }
        self._order_log[str(oid)] = entry
        if cloid:
            self._order_log[str(cloid)] = entry

    @staticmethod
    def _position_eligible_for_hour(pos: dict, hour_bucket: int) -> bool:
        if pos.get("opened_at_ms", 0) > hour_bucket:
            return False
        return True

    def _capture_pending_funding_unlocked(
        self, now_ms: int, oracle_prices: Optional[Dict[str, float]] = None
    ) -> bool:
        """Record any crossed hourly funding boundaries for open positions so
        late or failed fundingHistory responses are retried and settled with
        the size and oracle price held at the hour."""
        if not self._positions:
            return False
        last_hour = (int(now_ms) // HOUR_MS) * HOUR_MS
        if last_hour <= 0:
            return False
        changed = False
        oracles = oracle_prices or self._last_oracle_prices
        for coin, pos in self._positions.items():
            if abs(pos["szi"]) <= SIZE_EPS:
                continue
            opened_ms = int(pos.get("opened_at_ms", 0))
            first_cand = (opened_ms // HOUR_MS) * HOUR_MS
            start_h = first_cand
            if self._last_active_ms > 0:
                start_h = max(first_cand, (self._last_active_ms // HOUR_MS) * HOUR_MS)
            h = start_h
            while h <= last_hour:
                if self._position_eligible_for_hour(pos, h):
                    fid = f"{coin}:{h}"
                    if fid not in self._applied_funding_hours and fid not in self._pending_funding:
                        px = (
                            oracles.get(coin)
                            or self._last_mark_prices.get(coin)
                            or float(pos["entry_px"])
                        )
                        self._pending_funding[fid] = {
                            "coin": coin,
                            "hour_ms": h,
                            "szi": float(pos["szi"]),
                            "oracle_px": float(px),
                            "captured_at_ms": int(now_ms),
                        }
                        # A freshly crossed hour should be queried promptly.
                        self._funding_backoff = FUNDING_RETRY_MIN_SEC
                        self._funding_retry_at = 0.0
                        changed = True
                h += HOUR_MS
        return changed

    def _abandon_pending_funding_unlocked(
        self, fid: str, reason: str, now_ms: int
    ) -> bool:
        entry = self._pending_funding.pop(fid, None)
        if entry is None:
            return False
        self._applied_funding_hours.add(fid)
        record = {
            "id": fid,
            "coin": entry["coin"],
            "hour_ms": int(entry["hour_ms"]),
            "szi": float(entry["szi"]),
            "oracle_px": float(entry["oracle_px"]),
            "reason": reason,
            "time": int(now_ms),
        }
        self._abandoned_funding.append(record)
        msg = (
            f"[PAPER] Giving up on missing funding rate for {entry['coin']} "
            f"hour {entry['hour_ms']} ({reason}); settling with $0 funding"
        )
        logger.warning(msg)
        self.catch_up_notes.append(msg)
        return True

    def _settle_funding_entry_unlocked(
        self,
        coin: str,
        event_time_ms: int,
        hour_bucket: int,
        funding_rate: float,
        szi: float,
        oracle_px: float,
    ) -> bool:
        fid = f"{coin}:{hour_bucket}"
        if fid in self._applied_funding_hours:
            self._pending_funding.pop(fid, None)
            return False
        if abs(szi) <= SIZE_EPS:
            self._pending_funding.pop(fid, None)
            return False
        # Hyperliquid rule: long pays when funding_rate > 0, short receives.
        usdc = -szi * oracle_px * funding_rate
        self._cash += usdc
        self._applied_funding_hours.add(fid)
        self._pending_funding.pop(fid, None)
        self._funding_payments.append({
            "id": fid,
            "coin": coin,
            "time": int(event_time_ms),
            "hour_ms": int(hour_bucket),
            "usdc": usdc,
            "funding_rate": funding_rate,
            "price": oracle_px,
            "szi": szi,
        })
        return True

    def _apply_funding_payment_unlocked(
        self,
        coin: str,
        hour_ms: int,
        funding_rate: float,
        oracle_px: float,
    ) -> bool:
        """Apply one hourly funding payment for coin. Uses saved pending size if
        available, otherwise current position (deduplicated per coin/hour)."""
        hour_bucket = (int(hour_ms) // HOUR_MS) * HOUR_MS
        fid = f"{coin}:{hour_bucket}"
        if fid in self._applied_funding_hours:
            self._pending_funding.pop(fid, None)
            return False
        pending = self._pending_funding.get(fid)
        if pending is not None:
            return self._settle_funding_entry_unlocked(
                coin,
                int(hour_ms),
                hour_bucket,
                funding_rate,
                float(pending["szi"]),
                float(pending["oracle_px"]),
            )
        pos = self._positions.get(coin)
        if pos is None or abs(pos["szi"]) <= SIZE_EPS:
            return False
        if not self._position_eligible_for_hour(pos, hour_bucket):
            return False
        if oracle_px <= 0:
            oracle_px = self._last_oracle_prices.get(coin) or self._last_mark_prices.get(coin) or pos["entry_px"]
        return self._settle_funding_entry_unlocked(
            coin, int(hour_ms), hour_bucket, funding_rate, float(pos["szi"]), float(oracle_px)
        )

    def _cancel_orders_for_coin_unlocked(self, coin: str, status: str = "canceled", now_ms: Optional[int] = None) -> None:
        remaining = []
        for o in self._open_orders:
            if o["coin"] == coin:
                self._log_order_unlocked(
                    int(o["oid"]), coin, o["side"] == "B",
                    float(o["origSz"]), float(o["sz"]), status, now_ms=now_ms,
                )
            else:
                remaining.append(o)
        self._open_orders = remaining

    def _trigger_hit(self, order: dict, mark_px: float) -> bool:
        trigger_px = float(order["triggerPx"])
        is_buy = order["side"] == "B"
        tpsl = order["tpsl"]
        # Long closing order is sell (is_buy=False): SL below, TP above.
        # Short closing order is buy (is_buy=True): SL above, TP below.
        if not is_buy:
            return mark_px <= trigger_px if tpsl == "sl" else mark_px >= trigger_px
        return mark_px >= trigger_px if tpsl == "sl" else mark_px <= trigger_px

    def _fire_trigger_book_unlocked(
        self, order: dict, book: dict, now_ms: int
    ) -> bool:
        coin = order["coin"]
        oid = int(order["oid"])
        is_buy = order["side"] == "B"
        orig_sz = float(order["origSz"])
        limit_px = float(order["limitPx"])
        pos = self._positions.get(coin)
        # Reduce-only: must reduce an opposing position.
        if pos is None or (pos["szi"] > 0) == is_buy:
            self._open_orders = [o for o in self._open_orders if o["oid"] != oid]
            self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz, "reduceOnlyCanceled", now_ms=now_ms)
            return True

        sz_decimals = self._sz_decimals(coin)
        target_sz = min(float(order["sz"]), abs(pos["szi"]))
        filled, notional, _ = walk_order_book(book, is_buy, target_sz, limit_px, sz_decimals)
        self._open_orders = [o for o in self._open_orders if o["oid"] != oid]
        if filled <= SIZE_EPS:
            self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz, "iocCancelRejected", now_ms=now_ms)
            return True

        avg_px = notional / filled
        self._apply_fill_unlocked(
            coin, is_buy, filled, avg_px, oid=oid, now_ms=now_ms,
            reason=f"trigger_{order['tpsl']}",
        )
        self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz - filled, "filled", now_ms=now_ms)
        return True

    def _liquidate_live_unlocked(
        self,
        mark_prices: Dict[str, float],
        books: Dict[str, dict],
        now_ms: int,
    ) -> bool:
        """Liquidate all open positions when equity < maintenance margin."""
        if not self._positions:
            return False
        equity = self._compute_equity_unlocked(mark_prices)
        mm = self._compute_maintenance_margin_unlocked(mark_prices)
        if equity >= mm:
            return False

        backstop = equity < (2.0 / 3.0) * mm
        coins = sorted(self._positions.keys())
        last_fill: Optional[dict] = None

        for coin in coins:
            pos = self._positions.get(coin)
            if pos is None:
                continue
            is_buy = pos["szi"] < 0
            qty = abs(pos["szi"])
            mpx = self._mark_price_for(coin, mark_prices)
            oid = self._next_oid
            self._next_oid += 1

            filled = 0.0
            notional = 0.0
            if not backstop and coin in books:
                try:
                    sz_dec = self._sz_decimals(coin)
                    # Book liquidation walks the full available book.
                    extreme_limit = mpx * 100.0 if is_buy else 0.0
                    filled, notional, _ = walk_order_book(
                        books[coin], is_buy, qty, extreme_limit, sz_dec
                    )
                except Exception:
                    filled = 0.0

            if filled > SIZE_EPS:
                avg_px = notional / filled
                last_fill = self._apply_fill_unlocked(
                    coin, is_buy, filled, avg_px, oid=oid, now_ms=now_ms, reason="liquidation"
                )
            rem = round(qty - filled, 8)
            if rem > SIZE_EPS:
                # Backstop closes the remainder at mark price.
                backstop = True
                oid2 = self._next_oid
                self._next_oid += 1
                last_fill = self._apply_fill_unlocked(
                    coin, is_buy, rem, mpx, oid=oid2, now_ms=now_ms, reason="liquidation_backstop"
                )
            self._cancel_orders_for_coin_unlocked(coin, status="liquidatedCanceled", now_ms=now_ms)

        # Backstop liquidation transfers remaining margin to the liquidator vault
        # (and prevents negative account equity). Adjust cash cleanly to 0.0
        # while recording the exact liquidation_penalty for conservation of money.
        if (backstop or self._cash < 0.0) and last_fill is not None:
            penalty = self._cash
            if abs(penalty) > 1e-12:
                self._cash = 0.0
                prev_pen = float(last_fill.get("liquidation_penalty", "0.0"))
                last_fill["liquidation_penalty"] = str(prev_pen + penalty)

        return True

    def _liquidate_candle_unlocked(
        self,
        liq_prices: Dict[str, float],
        now_ms: int,
    ) -> bool:
        """Candle-based liquidation during downtime catch-up."""
        if not self._positions:
            return False
        equity = self._compute_equity_unlocked(liq_prices)
        mm = self._compute_maintenance_margin_unlocked(liq_prices)
        if equity >= mm:
            return False

        backstop = equity < (2.0 / 3.0) * mm
        last_fill: Optional[dict] = None
        for coin in sorted(self._positions.keys()):
            pos = self._positions.get(coin)
            if pos is None:
                continue
            is_buy = pos["szi"] < 0
            qty = abs(pos["szi"])
            mpx = self._mark_price_for(coin, liq_prices)
            fill_px = mpx * (1 + DOWNTIME_LIQ_SLIPPAGE_PCT if is_buy else 1 - DOWNTIME_LIQ_SLIPPAGE_PCT)
            fill_px = max(1e-9, fill_px)
            oid = self._next_oid
            self._next_oid += 1
            last_fill = self._apply_fill_unlocked(
                coin, is_buy, qty, fill_px, oid=oid, now_ms=now_ms,
                reason="liquidation_backstop" if backstop else "liquidation",
            )
            self._cancel_orders_for_coin_unlocked(coin, status="liquidatedCanceled", now_ms=now_ms)

        if (backstop or self._cash < 0.0) and last_fill is not None:
            penalty = self._cash
            if abs(penalty) > 1e-12:
                self._cash = 0.0
                prev_pen = float(last_fill.get("liquidation_penalty", "0.0"))
                last_fill["liquidation_penalty"] = str(prev_pen + penalty)
        return True

    # ------------------------------------------------------------------
    # Downtime catch-up (1m candles + fundingHistory in chronological order)
    # ------------------------------------------------------------------

    def _catch_up_sync(self) -> List[str]:
        now_ms = self._now_ms()
        with self._lock:
            if self._caught_up:
                return []
            if not self._positions or self._last_active_ms <= 0:
                self._caught_up = True
                self._last_active_ms = max(self._last_active_ms, now_ms)
                self._save_account()
                return []
            start_ms = self._last_active_ms
            if now_ms <= start_ms:
                # System clock moved backward: never rewind or re-apply.
                self._caught_up = True
                return []
            crossed_hour = (now_ms // HOUR_MS) > (start_ms // HOUR_MS)
            if (now_ms - start_ms) < 60_000 and not crossed_hour:
                self._caught_up = True
                self._last_active_ms = max(self._last_active_ms, now_ms)
                self._save_account()
                return []
            if self._monotonic() < self._catch_up_retry_at:
                raise ExchangeUnavailable("downtime catch-up backing off before retry")
            coins = sorted(self._positions.keys())

        # Fetch historical candles and funding outside the lock.
        # Fail closed on transient errors: never mark the gap done until fetched.
        candles_by_coin: Dict[str, List[dict]] = {}
        funding_events: List[Tuple[int, str, float]] = []
        try:
            for coin in coins:
                if now_ms - start_ms >= 60_000:
                    _, bars = self._fetch_candles_for_gap(coin, start_ms, now_ms)
                    candles_by_coin[coin] = bars
                if crossed_hour:
                    try:
                        hist = self._fetch_funding_history(coin, start_ms, now_ms)
                        for h in hist:
                            t_ms = int(h["time"])
                            if start_ms <= t_ms <= now_ms:
                                funding_events.append((t_ms, coin, float(h["fundingRate"])))
                    except Exception as exc:
                        if self._is_permanent_coin_error(exc) or self._coin_is_delisted_or_missing(coin):
                            msg = (
                                f"[PAPER] Downtime funding history permanently rejected for "
                                f"{coin} ({str(exc)[:80]}); skipping funding replay"
                            )
                            logger.warning(msg)
                            self.catch_up_notes.append(msg)
                        else:
                            raise ExchangeUnavailable(
                                f"downtime funding history failed for {coin}: {str(exc)[:120]}"
                            ) from exc
        except ExchangeUnavailable as exc:
            wait = 60.0 if self._is_429(exc) else self._catch_up_backoff
            self._catch_up_retry_at = self._monotonic() + wait
            self._catch_up_backoff = min(self._catch_up_backoff * 2.0, 120.0)
            logger.warning("Downtime catch-up deferred (retrying in %.0fs): %s", wait, exc)
            raise

        self._catch_up_retry_at = 0.0
        self._catch_up_backoff = 15.0
        funding_events.sort(key=lambda x: x[0])

        # Group candles by bar open timestamp across all coins.
        bars_by_time: Dict[int, Dict[str, dict]] = {}
        for coin, bars in candles_by_coin.items():
            for bar in bars:
                t_open = int(bar["t"])
                t_close = int(bar.get("T", t_open))
                if t_close < start_ms or t_open > now_ms:
                    continue
                bars_by_time.setdefault(t_open, {})[coin] = bar

        sorted_times = sorted(bars_by_time.keys())

        with self._lock:
            # Another thread may have replayed this gap during the download. Doing
            # it again would apply old prices to positions opened since.
            if self._caught_up or self._last_active_ms != start_ms:
                return []
            self._load_universe()
            sim_px: Dict[str, float] = {
                c: self._mark_price_for(c, self._last_mark_prices) for c in self._positions
            }
            f_idx = 0

            def apply_funding_up_to(limit_ms: int) -> None:
                nonlocal f_idx
                while f_idx < len(funding_events) and funding_events[f_idx][0] <= limit_ms:
                    f_ts, f_coin, f_rate = funding_events[f_idx]
                    f_idx += 1
                    if f_coin not in self._positions:
                        continue
                    px = sim_px.get(f_coin) or self._mark_price_for(f_coin, self._last_mark_prices)
                    if self._apply_funding_payment_unlocked(f_coin, f_ts, f_rate, px):
                        # Funding itself can push equity below maintenance margin.
                        self._liquidate_candle_unlocked(sim_px, f_ts)

            for t_open in sorted_times:
                if not self._positions:
                    break
                bar_map = bars_by_time[t_open]
                # Apply funding that settled at or before this bar's open.
                apply_funding_up_to(t_open)
                if not self._positions:
                    break

                # 1. Check bar open for gap liquidation.
                open_px = dict(sim_px)
                for c, b in bar_map.items():
                    open_px[c] = float(b["o"])
                if self._liquidate_candle_unlocked(open_px, t_open):
                    break

                # 2. Check SL triggers first (if a candle touches both SL and TP,
                #    assume the stop).
                sl_fired_coins: set[str] = set()
                for c, b in bar_map.items():
                    pos = self._positions.get(c)
                    if pos is None:
                        continue
                    o_px, h_px, l_px = float(b["o"]), float(b["h"]), float(b["l"])
                    adverse = l_px if pos["szi"] > 0 else h_px
                    sl_orders = [
                        ord_ for ord_ in list(self._open_orders)
                        if ord_["coin"] == c and ord_["tpsl"] == "sl"
                    ]
                    for ord_ in sl_orders:
                        if c not in self._positions:
                            break
                        if self._trigger_hit(ord_, adverse):
                            self._fire_candle_trigger_unlocked(ord_, o_px, h_px, l_px, t_open)
                            sl_fired_coins.add(c)

                if not self._positions:
                    break

                # 3. Check liquidation at adverse extremes across remaining positions.
                worst_px = dict(open_px)
                for c, b in bar_map.items():
                    pos = self._positions.get(c)
                    if pos is None:
                        continue
                    worst_px[c] = float(b["l"]) if pos["szi"] > 0 else float(b["h"])
                if self._liquidate_candle_unlocked(worst_px, t_open):
                    break

                # 4. Check TP triggers on coins that did NOT hit SL in this candle.
                for c, b in bar_map.items():
                    if c in sl_fired_coins or c not in self._positions:
                        continue
                    pos = self._positions[c]
                    o_px, h_px, l_px = float(b["o"]), float(b["h"]), float(b["l"])
                    favorable = h_px if pos["szi"] > 0 else l_px
                    tp_orders = [
                        ord_ for ord_ in list(self._open_orders)
                        if ord_["coin"] == c and ord_["tpsl"] == "tp"
                    ]
                    for ord_ in tp_orders:
                        if c not in self._positions:
                            break
                        if self._trigger_hit(ord_, favorable):
                            self._fire_candle_trigger_unlocked(ord_, o_px, h_px, l_px, t_open)

                # 5. Update prices to candle close.
                for c, b in bar_map.items():
                    c_px = float(b["c"])
                    sim_px[c] = c_px
                    self._last_mark_prices[c] = c_px

            # Apply any remaining funding events after the last candle up to now_ms.
            if self._positions:
                apply_funding_up_to(now_ms)
                # Preserve any crossed hour whose rate has not been published yet.
                self._capture_pending_funding_unlocked(now_ms, oracle_prices=sim_px)

            self._last_active_ms = max(self._last_active_ms, now_ms)
            self._caught_up = True
            self._save_account()
            notes = list(self.catch_up_notes)
            self.catch_up_notes.clear()
            return notes

    def _fire_candle_trigger_unlocked(
        self, order: dict, o_px: float, h_px: float, l_px: float, now_ms: int
    ) -> None:
        """Execute a triggered resting SL/TP during candle-based catch-up."""
        coin = order["coin"]
        oid = int(order["oid"])
        is_buy = order["side"] == "B"
        orig_sz = float(order["origSz"])
        trigger_px = float(order["triggerPx"])
        limit_px = float(order["limitPx"])
        pos = self._positions.get(coin)

        self._open_orders = [o for o in self._open_orders if o["oid"] != oid]
        if pos is None or (pos["szi"] > 0) == is_buy:
            self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz, "reduceOnlyCanceled", now_ms=now_ms)
            return

        # Conservative fill price within the candle: if open gapped past trigger,
        # fill at open; otherwise fill at trigger. Check against limit_px.
        if order["tpsl"] == "sl":
            fill_px = min(o_px, trigger_px) if not is_buy else max(o_px, trigger_px)
        else:
            fill_px = max(o_px, trigger_px) if not is_buy else min(o_px, trigger_px)

        # If gapped beyond the trigger's limit_px and candle never traded back
        # inside limit_px, the triggered IOC cannot match.
        if (not is_buy and fill_px < limit_px and h_px < limit_px) or (
            is_buy and fill_px > limit_px and l_px > limit_px
        ):
            self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz, "iocCancelRejected", now_ms=now_ms)
            return
        if not is_buy:
            fill_px = max(fill_px, limit_px)
        else:
            fill_px = min(fill_px, limit_px)

        qty = min(float(order["sz"]), abs(pos["szi"]))
        self._apply_fill_unlocked(
            coin, is_buy, qty, fill_px, oid=oid, now_ms=now_ms,
            reason=f"trigger_{order['tpsl']}",
        )
        self._log_order_unlocked(oid, coin, is_buy, orig_sz, orig_sz - qty, "filled", now_ms=now_ms)

    async def catch_up(self) -> List[str]:
        return await asyncio.to_thread(self._catch_up_sync)

    # ------------------------------------------------------------------
    # Live step: evaluate funding, triggers & liquidation on mark prices
    # ------------------------------------------------------------------

    def _needs_live_gap_catch_up_unlocked(self, now_ms: int) -> bool:
        """True if positions are open and more than LIVE_GAP_CATCH_UP_MS has
        elapsed since the last verified live step (e.g. laptop sleep or outage)."""
        return (
            bool(self._positions)
            and self._last_active_ms > 0
            and (now_ms - self._last_active_ms) > LIVE_GAP_CATCH_UP_MS
        )

    def _step_live_sync(self) -> None:
        now_ms = self._now_ms()
        prefetched_meta = None
        with self._lock:
            startup_pending = not self._caught_up
            live_gap = self._caught_up and self._needs_live_gap_catch_up_unlocked(now_ms)

        if live_gap:
            # Verify the exchange is actually reachable before replaying a live
            # sleep/outage gap, so an ongoing outage never advances _last_active_ms.
            try:
                prefetched_meta = self.info.meta_and_asset_ctxs()
                self._note_weight("metaAndAssetCtxs", 20)
            except Exception as exc:
                raise ExchangeUnavailable(
                    f"exchange unreachable during gap: {str(exc)[:120]}"
                ) from exc
            with self._lock:
                self._caught_up = False
                self._meta_cache = (0.0, None)
                self._mids_cache = (0.0, {})
            startup_pending = True

        if startup_pending:
            self._catch_up_sync()
            now_ms = self._now_ms()
            if prefetched_meta is not None:
                self._apply_meta_ctxs_response(prefetched_meta)

        with self._lock:
            has_pos = bool(self._positions)
            has_orders = bool(self._open_orders)
            has_pending_funding = bool(self._pending_funding)

        if not has_pos and not has_orders and not has_pending_funding:
            with self._lock:
                self._last_active_ms = max(self._last_active_ms, now_ms)
            return

        # Fetch fresh mark & oracle prices (cached 15s while positions open).
        if has_pos or has_orders:
            try:
                self._fetch_meta_ctxs_cached()
            except Exception as exc:
                raise ExchangeUnavailable(f"mark prices unavailable: {str(exc)[:120]}") from exc

        # Capture any newly crossed funding hours with the size & oracle price
        # held at the hour before any trigger, liquidation, or close mutates them.
        changed = False
        pending_by_coin: Dict[str, Tuple[int, int]] = {}
        with self._lock:
            if self._capture_pending_funding_unlocked(now_ms):
                changed = True
            # Give up on any pending funding older than 24 hours immediately.
            for fid, entry in list(self._pending_funding.items()):
                if now_ms - int(entry["hour_ms"]) >= FUNDING_GIVE_UP_MS:
                    if self._abandon_pending_funding_unlocked(fid, "funding_timeout_24h", now_ms):
                        changed = True
            if self._pending_funding and self._monotonic() >= self._funding_retry_at:
                for entry in self._pending_funding.values():
                    c = entry["coin"]
                    h = int(entry["hour_ms"])
                    lo, hi = pending_by_coin.get(c, (h, h))
                    pending_by_coin[c] = (min(lo, h), max(hi, h))

        # Fetch funding history outside the lock for every coin with unsettled hours.
        funding_to_apply: List[Tuple[int, str, float]] = []
        returned_hours_by_coin: Dict[str, set[int]] = {}
        delisted_coins: set[str] = set()
        fetch_failed = False
        rate_limited = False
        for coin, (min_h, _max_h) in sorted(pending_by_coin.items()):
            if self._coin_is_delisted_or_missing(coin):
                delisted_coins.add(coin)
                continue
            try:
                hist = self._fetch_funding_history(coin, max(0, min_h - 5_000), now_ms)
                hours_seen: set[int] = set()
                for h in hist:
                    t_ms = int(h["time"])
                    hours_seen.add((t_ms // HOUR_MS) * HOUR_MS)
                    funding_to_apply.append((t_ms, coin, float(h["fundingRate"])))
                returned_hours_by_coin[coin] = hours_seen
            except Exception as exc:
                if self._is_permanent_coin_error(exc):
                    delisted_coins.add(coin)
                else:
                    fetch_failed = True
                    if self._is_429(exc):
                        rate_limited = True
                    logger.warning("Funding history check failed for %s: %s", coin, exc)
        funding_to_apply.sort(key=lambda x: x[0])

        # Determine which triggers are hit and whether liquidation is needed,
        # so we can fetch l2Books outside self._lock.
        with self._lock:
            mark_prices = dict(self._last_mark_prices)
            oracle_prices = dict(self._last_oracle_prices)
            for f_ts, f_coin, f_rate in funding_to_apply:
                px = oracle_prices.get(f_coin) or mark_prices.get(f_coin, 0.0)
                if self._apply_funding_payment_unlocked(f_coin, f_ts, f_rate, px):
                    changed = True

            # Give up on unsettled hours when the coin is delisted or when a
            # later hour was already published while this hour was omitted.
            for fid, entry in list(self._pending_funding.items()):
                coin = entry["coin"]
                h_ms = int(entry["hour_ms"])
                if coin in delisted_coins:
                    if self._abandon_pending_funding_unlocked(fid, "coin_delisted", now_ms):
                        changed = True
                elif coin in returned_hours_by_coin:
                    seen = returned_hours_by_coin[coin]
                    if h_ms not in seen and any(rh > h_ms for rh in seen):
                        if self._abandon_pending_funding_unlocked(fid, "later_hour_published", now_ms):
                            changed = True

            if not self._pending_funding:
                self._funding_retry_at = 0.0
                self._funding_backoff = FUNDING_RETRY_MIN_SEC
            elif fetch_failed or pending_by_coin:
                wait = max(60.0, self._funding_backoff) if rate_limited else self._funding_backoff
                self._funding_retry_at = self._monotonic() + wait
                self._funding_backoff = min(self._funding_backoff * 2.0, FUNDING_RETRY_MAX_SEC)

            hit_orders = [
                o for o in self._open_orders
                if o["coin"] in mark_prices and self._trigger_hit(o, mark_prices[o["coin"]])
            ]
            liq_needed = False
            if self._positions:
                eq = self._compute_equity_unlocked(mark_prices)
                mm = self._compute_maintenance_margin_unlocked(mark_prices)
                liq_needed = eq < mm
            coins_needing_books = {o["coin"] for o in hit_orders}
            if liq_needed:
                coins_needing_books |= set(self._positions.keys())

        books: Dict[str, dict] = {}
        for coin in sorted(coins_needing_books):
            try:
                books[coin] = self._fetch_l2_book(coin)
            except Exception as exc:
                logger.warning("l2Book fetch failed during trigger/liq for %s: %s", coin, exc)

        with self._lock:
            for o in hit_orders:
                # Re-verify order is still open (never fire twice).
                if not any(cur["oid"] == o["oid"] for cur in self._open_orders):
                    continue
                book = books.get(o["coin"])
                if book is None:
                    continue
                if self._fire_trigger_book_unlocked(o, book, now_ms):
                    changed = True

            if self._positions:
                if self._liquidate_live_unlocked(mark_prices, books, now_ms):
                    changed = True

            if now_ms > self._last_active_ms:
                self._last_active_ms = now_ms
            # Persist _last_active_ms at least once a minute while positions/orders
            # are open so a restart never replays hours already lived through.
            if (self._positions or self._open_orders or self._pending_funding) and (
                self._last_active_ms - self._last_saved_active_ms >= 60_000
            ):
                changed = True
            if changed:
                self._save_account()

    # ------------------------------------------------------------------
    # Public HyperLiquidClient-compatible account & order API
    # ------------------------------------------------------------------

    async def get_open_positions(self) -> Dict[str, dict]:
        await asyncio.to_thread(self._step_live_sync)
        with self._lock:
            return {
                c: {"szi": float(p["szi"]), "entry_px": float(p["entry_px"])}
                for c, p in self._positions.items()
                if abs(float(p["szi"])) > SIZE_EPS
            }

    async def get_equity(self) -> Tuple[float, float]:
        await asyncio.to_thread(self._step_live_sync)
        with self._lock:
            mark_prices = dict(self._last_mark_prices)
            equity = self._compute_equity_unlocked(mark_prices)
            im = self._compute_initial_margin_unlocked(mark_prices)
            available = max(0.0, equity - im)
            return equity, available

    async def get_open_orders(self) -> List[dict]:
        await asyncio.to_thread(self._step_live_sync)
        with self._lock:
            return [dict(o) for o in self._open_orders]

    async def get_order(self, oid: Any) -> Optional[dict]:
        with self._lock:
            known = self._order_log.get(str(oid))
            if known is None:
                return None
            order = known["order"]
            size = float(order["origSz"])
            return {
                "status": known["status"],
                "oid": order["oid"],
                "time": order["timestamp"],
                "size": size,
                "filled": size - float(order["sz"]),
            }

    async def get_funding(self, coin: str, since_ms: float, until_ms: float) -> float:
        with self._lock:
            total = 0.0
            for p in self._funding_payments:
                if p["coin"] != coin:
                    continue
                h_ms = int(p.get("hour_ms", (int(p["time"]) // HOUR_MS) * HOUR_MS))
                if since_ms <= h_ms <= until_ms:
                    total += float(p["usdc"])
            return total

    def has_pending_funding(self, coin: str, since_ms: float, until_ms: float) -> bool:
        """True if any unsettled funding hour for *coin* falls in [since_ms, until_ms]."""
        with self._lock:
            return any(
                p["coin"] == coin and since_ms <= int(p["hour_ms"]) <= until_ms
                for p in self._pending_funding.values()
            )

    def get_funding_events(self, since_ms: float = 0.0) -> List[dict]:
        """Return applied funding payments for decision-record synchronization."""
        with self._lock:
            return [dict(p) for p in self._funding_payments if p["time"] >= since_ms]

    def get_abandoned_funding_events(self) -> List[dict]:
        """Return funding hours that were abandoned so decision records log them."""
        with self._lock:
            return [dict(p) for p in self._abandoned_funding]

    async def get_closing_fills(self, coin: str, since_ms: float) -> List[dict]:
        closing = []
        with self._lock:
            fills = [dict(f) for f in self._fills if f["time"] >= int(since_ms)]
        for f in fills:
            start, sz = float(f["startPosition"]), float(f["sz"])
            reduces = start > 0 if f["side"] == "A" else start < 0
            if f["coin"] != coin or not reduces or sz <= 0:
                continue
            closed = min(sz, abs(start))
            closing.append({
                "px": float(f["px"]),
                "sz": closed,
                "closedPnl": float(f["closedPnl"]),
                "fee": float(f["fee"]) * closed / sz,
                "liquidation_penalty": float(f.get("liquidation_penalty", "0.0")) * closed / sz,
                "reason": f.get("reason", "exchange"),
                "oid": f["oid"],
                "id": str(f["tid"]),
                "time": int(f["time"]),
            })
        return sorted(closing, key=lambda f: f["time"])

    async def resolve_entry(
        self, coin: str, cloid: str, created_at: float, is_buy: bool
    ) -> Optional[TradeResult]:
        with self._lock:
            ours = [
                f for f in self._fills
                if f["coin"] == coin and f.get("cloid") == cloid
            ]
            if not ours:
                return None
            size = sum(float(f["sz"]) for f in ours)
            notional = sum(float(f["px"]) * float(f["sz"]) for f in ours)
            fee = sum(float(f["fee"]) for f in ours)
            filled_at = min(int(f["time"]) for f in ours) / 1000.0
            res = _filled(
                notional / size,
                round(size, 8),
                ours[0]["oid"],
                fee=fee,
                fill_id=str(ours[0]["tid"]),
            )
            res.timestamp = filled_at
            return res

    # ------------------------------------------------------------------
    # Order execution (IOC through live mainnet l2Book)
    # ------------------------------------------------------------------

    def submit_ioc_order(
        self,
        coin: str,
        is_buy: bool,
        size: float,
        limit_px: float,
        *,
        reduce_only: bool = False,
        cloid: Optional[str] = None,
        book: Optional[dict] = None,
    ) -> TradeResult:
        """Validate and match an IOC order against l2Book. Synchronous core."""
        try:
            asset = self._coin_asset(coin)
            sz_decimals = int(asset["szDecimals"])
        except Exception as exc:
            return _failed(str(exc)[:200])

        if not is_valid_size(size, sz_decimals):
            return _failed(f"Order has invalid size. coin={coin}")
        if not is_valid_price(limit_px, sz_decimals):
            return _failed(f"Price must be divisible by tick size. coin={coin}")

        # Any pending downtime/sleep gap must be caught up (triggers, liquidation,
        # funding applied) BEFORE a new order can match.
        with self._lock:
            gap_pending = (not self._caught_up) or self._needs_live_gap_catch_up_unlocked(
                self._now_ms()
            )
        if gap_pending:
            try:
                self._step_live_sync()
            except Exception as exc:
                return _failed(f"Gap catch-up failed before order: {str(exc)[:160]}")

        if book is None:
            try:
                book = self._fetch_l2_book(coin)
            except Exception as exc:
                return _failed(f"Order book unavailable: {str(exc)[:160]}")

        now_ms = self._now_ms()
        with self._lock:
            was_flat = not self._positions
            # Capture any crossed funding hour using the size held BEFORE this fill.
            self._capture_pending_funding_unlocked(now_ms)
            leverage = self._applied_leverage(coin)
            existing = self._positions.get(coin)
            held = existing["szi"] if existing else 0.0

            if reduce_only:
                if abs(held) <= SIZE_EPS or (held > 0) == is_buy:
                    return _failed(f"Reduce only order would increase position. coin={coin}")
                size = min(size, abs(held))

            # Estimate reference price from book/mid for minimum notional & margin checks.
            levels = book.get("levels") or [[], []]
            bids, asks = levels[0] or [], levels[1] or []
            if bids and asks:
                book_mid = (float(bids[0]["px"]) + float(asks[0]["px"])) / 2.0
            elif asks:
                book_mid = float(asks[0]["px"])
            elif bids:
                book_mid = float(bids[0]["px"])
            else:
                book_mid = self._last_mark_prices.get(coin, limit_px)

            mark_prices = dict(self._last_mark_prices)
            if coin not in mark_prices or mark_prices[coin] <= 0:
                mark_prices[coin] = book_mid

            if not reduce_only and size * book_mid < MIN_ORDER_NOTIONAL_USD - 1e-9:
                return _failed(
                    f"Order must have minimum value of ${MIN_ORDER_NOTIONAL_USD:.0f}."
                )

            filled, notional, spread = walk_order_book(
                book, is_buy, size, limit_px, sz_decimals
            )

            oid = self._next_oid
            self._next_oid += 1

            if filled <= SIZE_EPS:
                self._log_order_unlocked(
                    oid, coin, is_buy, size, size, "iocCancelRejected", cloid=cloid, now_ms=now_ms
                )
                self._save_account()
                return _failed(
                    f"Order could not immediately match against any resting orders. coin={coin}"
                )

            avg_px = notional / filled
            if not reduce_only and notional < MIN_ORDER_NOTIONAL_USD - 1e-9:
                self._log_order_unlocked(
                    oid, coin, is_buy, size, size, "iocCancelRejected", cloid=cloid, now_ms=now_ms
                )
                self._save_account()
                return _failed(
                    f"Order must have minimum value of ${MIN_ORDER_NOTIONAL_USD:.0f}."
                )

            # Margin check: never accept an order that leaves negative free margin.
            if not reduce_only:
                if not self._has_sufficient_margin_unlocked(
                    coin, is_buy, size, filled, avg_px, leverage, mark_prices
                ):
                    self._log_order_unlocked(
                        oid, coin, is_buy, size, size, "marginCanceled", cloid=cloid, now_ms=now_ms
                    )
                    self._save_account()
                    return _failed(f"Insufficient margin to place order. coin={coin}")

            fill = self._apply_fill_unlocked(
                coin, is_buy, filled, avg_px, oid=oid, cloid=cloid,
                now_ms=now_ms, leverage=leverage, reason="order",
            )
            self._last_mark_prices[coin] = mark_prices[coin]
            # Only advance _last_active_ms here when transitioning from flat
            # (there was nothing unchecked to miss). When positions were already
            # open, only a completed live step or catch-up may advance it.
            if was_flat:
                self._last_active_ms = max(self._last_active_ms, now_ms)
            self._log_order_unlocked(
                oid, coin, is_buy, size, size - filled, "filled", cloid=cloid, now_ms=now_ms
            )
            self._save_account()

            res = _filled(
                avg_px,
                filled,
                oid,
                fee=float(fill["fee"]),
                fill_id=str(fill["tid"]),
                spread=spread,
            )
            res.timestamp = now_ms / 1000.0
            return res

    def _has_sufficient_margin_unlocked(
        self,
        coin: str,
        is_buy: bool,
        req_size: float,
        fill_size: float,
        fill_px: float,
        leverage: int,
        mark_prices: Dict[str, float],
    ) -> bool:
        """Check that both the requested order and actual fill leave free_margin >= 0."""
        mpx = mark_prices.get(coin) or fill_px
        existing = self._positions.get(coin)
        start_szi = existing["szi"] if existing else 0.0
        entry_px = existing["entry_px"] if existing else 0.0

        for sz_to_check in (req_size, fill_size):
            signed = sz_to_check if is_buy else -sz_to_check
            end_szi = round(start_szi + signed, 8)
            # Strictly reducing an existing position never requires new margin.
            if start_szi != 0 and start_szi * end_szi >= 0 and abs(end_szi) <= abs(start_szi) + SIZE_EPS:
                continue

            closed = min(sz_to_check, abs(start_szi)) if start_szi * signed < 0 else 0.0
            realized = (
                (fill_px - entry_px) * closed * (1.0 if start_szi > 0 else -1.0)
                if closed > 0
                else 0.0
            )
            fee = fill_px * sz_to_check * TAKER_FEE_RATE
            sim_cash = self._cash + realized - fee

            # Simulate unrealized PnL & initial margin for all positions after fill.
            sim_unrealized = 0.0
            sim_im = 0.0
            for c, p in self._positions.items():
                if c == coin:
                    continue
                c_mpx = self._mark_price_for(c, mark_prices)
                c_lev = max(1, int(p.get("leverage") or self._leverage.get(c) or config.MAX_LEVERAGE))
                sim_unrealized += (c_mpx - p["entry_px"]) * p["szi"]
                sim_im += abs(p["szi"]) * c_mpx / c_lev

            if abs(end_szi) > SIZE_EPS:
                if closed == 0:
                    new_entry = (abs(start_szi) * entry_px + sz_to_check * fill_px) / abs(end_szi)
                elif start_szi * end_szi < 0:
                    new_entry = fill_px
                else:
                    new_entry = entry_px
                sim_unrealized += (mpx - new_entry) * end_szi
                # Margin required uses the higher of mark price or execution price.
                sim_im += abs(end_szi) * max(mpx, fill_px) / leverage

            sim_equity = sim_cash + sim_unrealized
            if sim_equity - sim_im < -1e-9:
                return False
        return True

    async def place_market_order(
        self,
        coin: str,
        side: str,
        size: float,
        cloid: Optional[str] = None,
        before_send: Optional[Callable[[], Optional[str]]] = None,
    ) -> TradeResult:
        is_buy = side.lower() in ("buy", "long")
        try:
            await asyncio.to_thread(self._step_live_sync)
            sz = await asyncio.to_thread(self.format_size, size, coin)
            if sz <= 0:
                return _failed(f"Size {size} is below one lot of {coin}")
            await asyncio.to_thread(self._applied_leverage, coin)
            prices = await self.get_exchange_prices()
            limit_px = await asyncio.to_thread(
                self._market_limit, prices, coin, is_buy, config.SLIPPAGE_PCT
            )
            order_cloid = cloid or f"0x{secrets.token_hex(16)}"
            abort = before_send() if before_send else None
        except Exception as exc:
            logger.exception("Paper entry blocked for %s", coin)
            return _failed(f"Entry blocked: {str(exc)[:200]}")
        if abort:
            return _failed(abort)

        return await asyncio.to_thread(
            self.submit_ioc_order, coin, is_buy, sz, limit_px,
            reduce_only=False, cloid=order_cloid,
        )

    async def place_trigger_order(
        self,
        coin: str,
        side: str,
        size: float,
        trigger_price: float,
        is_tp: bool = False,
    ) -> dict:
        is_buy = side.lower() in ("buy", "long")
        tpsl = "tp" if is_tp else "sl"
        try:
            asset = await asyncio.to_thread(self._coin_asset, coin)
            sz_decimals = int(asset["szDecimals"])
            sz = await asyncio.to_thread(self.format_size, size, coin)
            if not is_valid_size(sz, sz_decimals):
                return _trigger_err(f"Order has invalid size. coin={coin}")
            trigger_px = self.format_price(trigger_price, coin)
            limit_px = self.format_price(
                trigger_price * (1 + TRIGGER_SLIPPAGE_PCT if is_buy else 1 - TRIGGER_SLIPPAGE_PCT),
                coin,
            )
            if not is_valid_price(trigger_px, sz_decimals) or not is_valid_price(limit_px, sz_decimals):
                return _trigger_err(f"Price must be divisible by tick size. coin={coin}")
        except Exception as exc:
            return _trigger_err(str(exc)[:200])

        now_ms = self._now_ms()
        with self._lock:
            oid = self._next_oid
            self._next_oid += 1
            order = {
                "coin": coin,
                "oid": oid,
                "isTrigger": True,
                "reduceOnly": True,
                "triggerPx": str(trigger_px),
                "limitPx": str(limit_px),
                "sz": str(sz),
                "origSz": str(sz),
                "tpsl": tpsl,
                "side": "B" if is_buy else "A",
                "isPositionTpsl": False,
                "orderType": "Take Profit Market" if is_tp else "Stop Market",
                "timestamp": now_ms,
            }
            self._open_orders.append(order)
            self._log_order_unlocked(oid, coin, is_buy, sz, sz, "open", now_ms=now_ms)
            self._save_account()
            return {
                "status": "ok",
                "response": {
                    "type": "order",
                    "data": {"statuses": [{"resting": {"oid": oid}}]},
                },
            }

    async def close_position(self, coin: str) -> TradeResult:
        try:
            positions, prices = await asyncio.gather(
                self.get_open_positions(), self.get_exchange_prices()
            )
            position = positions.get(coin)
            if position is None:
                return _failed(f"No open position for {coin}", already_flat=True)
            is_buy = position["szi"] < 0
            limit_px = await asyncio.to_thread(
                self._market_limit, prices, coin, is_buy, EXIT_SLIPPAGE_PCT
            )
            return await asyncio.to_thread(
                self.submit_ioc_order, coin, is_buy, abs(position["szi"]), limit_px,
                reduce_only=True,
            )
        except Exception as exc:
            logger.exception("Paper close_position failed for %s", coin)
            return _failed(str(exc)[:200])

    async def reduce_position(self, coin: str, size: float) -> TradeResult:
        """Partially close an open position with a reduce-only IOC order."""
        try:
            positions, prices = await asyncio.gather(
                self.get_open_positions(), self.get_exchange_prices()
            )
            position = positions.get(coin)
            if position is None:
                return _failed(f"No open position for {coin}", already_flat=True)
            held = abs(position["szi"])
            req_sz = await asyncio.to_thread(self.format_size, min(float(size), held), coin)
            if req_sz <= SIZE_EPS:
                return _failed(f"Reduce size {size} is below one lot of {coin}")
            is_buy = position["szi"] < 0
            limit_px = await asyncio.to_thread(
                self._market_limit, prices, coin, is_buy, EXIT_SLIPPAGE_PCT
            )
            return await asyncio.to_thread(
                self.submit_ioc_order, coin, is_buy, req_sz, limit_px,
                reduce_only=True,
            )
        except Exception as exc:
            logger.exception("Paper reduce_position failed for %s", coin)
            return _failed(str(exc)[:200])

    async def cancel_all_orders(self, coin: str, oids: Optional[List[int]] = None) -> bool:
        now_ms = self._now_ms()
        with self._lock:
            remaining = []
            changed = False
            for o in self._open_orders:
                match = o["coin"] == coin and (oids is None or o["oid"] in oids)
                if match:
                    changed = True
                    self._log_order_unlocked(
                        int(o["oid"]), coin, o["side"] == "B",
                        float(o["origSz"]), float(o["sz"]), "canceled", now_ms=now_ms,
                    )
                else:
                    remaining.append(o)
            if changed:
                self._open_orders = remaining
                self._save_account()
            return True


def _trigger_err(message: str) -> dict:
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"error": message}]}},
    }
