"""
HyperLiquid client wrapper for HyperAgent.

Maintains two SDK connections:
  - Mainnet Info client (read-only, no key needed) for market data
  - Testnet Exchange client (needs private key) for trading

All synchronous SDK calls are wrapped with asyncio.to_thread() so they
play nicely with Textual's async event loop.
"""

import asyncio
import copy
import math
import secrets
import threading
import time
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from hyperliquid import exchange as hl_exchange
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants as hl_constants
from hyperliquid.utils.types import Cloid
from eth_account import Account

from hyperagent import config

logger = logging.getLogger(__name__)

# Base-tier taker fee. Only used when the real fee of a fill is not available.
TAKER_FEE_RATE = 0.00045
# The SDK default is no timeout, which would hang a worker thread forever.
HTTP_TIMEOUT_SEC = 15
# Worst price a triggered native stop may fill at. The exchange stores this as
# the order's limit price, so a limit equal to the trigger would not fill
# through a gap.
TRIGGER_SLIPPAGE_PCT = 0.10
# Room for an exit to fill even in a thin book; SLIPPAGE_PCT limits only what an
# entry may cost.
EXIT_SLIPPAGE_PCT = 0.05
# The exchange refuses an entry order that arrives later than this.
ENTRY_EXPIRY_SEC = 15
# The exchange's delay in showing new orders, allowed for before an unseen entry
# order counts as dead.
EXPIRY_MARGIN_SEC = 30

_EMPTY_META = {"universe": []}
_EMPTY_SPOT_META = {"universe": [], "tokens": []}


class ExchangeUnavailable(RuntimeError):
    """Account state could not be determined. Never treat this as "flat"."""


class OrderOutcomeUnknown(RuntimeError):
    """The reply to an entry order was lost: it may or may not have filled."""


_nonce_lock = threading.Lock()
_last_nonce = 0


def _unique_timestamp_ms() -> int:
    """The SDK's nonce, made unique: the exchange refuses a repeated one, and
    several threads sign with the same key at once."""
    global _last_nonce
    with _nonce_lock:
        _last_nonce = max(int(time.time() * 1000), _last_nonce + 1)
        return _last_nonce


hl_exchange.get_timestamp_ms = _unique_timestamp_ms


class _SelfNamed(dict):
    """name -> coin map for perps, where the two are always identical."""

    def __missing__(self, name: str) -> str:
        return name


# ---------------------------------------------------------------------------
# Result type returned by order helpers
# ---------------------------------------------------------------------------

@dataclass
class TradeResult:
    success: bool
    order_id: Optional[str]
    executed_price: float
    executed_size: float
    error_message: Optional[str]
    timestamp: float
    already_flat: bool = False  # close requested but the exchange has no position
    fee: float = 0.0
    fill_id: Optional[str] = None
    spread: Optional[float] = None
    liquidation_penalty: float = 0.0


def _failed(message: str, already_flat: bool = False) -> TradeResult:
    return TradeResult(
        success=False, order_id=None, executed_price=0.0, executed_size=0.0,
        error_message=message, timestamp=time.time(), already_flat=already_flat,
    )


def _filled(
    price: float,
    size: float,
    order_id: Any,
    fee: Optional[float] = None,
    fill_id: Optional[str] = None,
    spread: Optional[float] = None,
    liquidation_penalty: float = 0.0,
) -> TradeResult:
    return TradeResult(
        success=True, order_id=str(order_id), executed_price=price,
        executed_size=size, error_message=None, timestamp=time.time(),
        fee=price * size * TAKER_FEE_RATE if fee is None else fee,
        fill_id=fill_id, spread=spread, liquidation_penalty=liquidation_penalty,
    )


def order_status(result: Any) -> Any:
    """First per-order status of an exchange response.

    {"error": reason} if the exchange refused, {"unknown": detail} if the answer
    does not tell. The top-level "ok" only means the request was well formed: a
    rejected order still comes back as "ok" with the reason in statuses[0].
    """
    top = result.get("status") if isinstance(result, dict) else None
    if top == "err":
        return {"error": f"Order rejected: {result.get('response')}"}
    if top != "ok":
        return {"unknown": f"No valid answer: {result}"}
    try:
        return result["response"]["data"]["statuses"][0]
    except (KeyError, IndexError, TypeError):
        return {"unknown": f"Unrecognised order response: {result}"}


def order_error(result: Any) -> Optional[str]:
    """None if the exchange accepted the order (resting, filled or armed)."""
    status = order_status(result)
    if status in ("waitingForTrigger", "waitingForFill"):
        return None
    if isinstance(status, dict):
        if "resting" in status or "filled" in status:
            return None
        return str(status.get("error") or status.get("unknown") or status)
    return str(status)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class HyperLiquidClient:
    """Unified async wrapper around the HyperLiquid Python SDK."""

    def __init__(self, private_key: str = "", testnet: bool = True):
        # ----- Mainnet Info (read-only, public) -----
        # The HL SDK's Info() constructor makes a blocking spotMeta HTTP
        # call on init. If DNS/network is flaky at app launch, this used
        # to raise and crash the whole app before workers could start.
        # Now we retry a few times with backoff, and if still failing,
        # log clearly and let the app boot anyway — background workers
        # will recover once the network returns (get_prices/etc. already
        # handle ConnectionError in their own loops).
        import requests
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
        session.mount("https://", adapter)

        self.info = self._init_info_with_retries(
            hl_constants.MAINNET_API_URL, session, max_retries=3
        )

        # Account-state Info: pointed at the same network the Exchange
        # trades on. Mainnet info is correct for market data (deep liquidity,
        # public) but wrong for user_state — the user's positions live on
        # whichever network we're trading on, so reconciliation would see
        # an empty account if we used the mainnet Info here.
        account_url = (
            hl_constants.TESTNET_API_URL if testnet
            else hl_constants.MAINNET_API_URL
        )
        self.account_info = self._init_info_with_retries(
            account_url, session, max_retries=3
        )

        # ----- Testnet Exchange (trading) -----
        self.exchange: Optional[Exchange] = None
        self.address: Optional[str] = None

        key = private_key or config.HL_AGENT_PRIVATE_KEY
        if key:
            account = Account.from_key(key)
            agent_addr = account.address
            # Agent-wallet mode: agent key signs, trades target the main
            # wallet via account_address. If HL_MAIN_ADDRESS is absent we
            # fall back to single-key mode (the signer is also the master),
            # covering legacy TESTNET_PRIVATE_KEY setups that haven't migrated.
            main_addr = config.HL_MAIN_ADDRESS or agent_addr
            self.address = main_addr
            base_url = (
                hl_constants.TESTNET_API_URL if testnet
                else hl_constants.MAINNET_API_URL
            )
            # Empty metadata keeps the constructor off the network; the
            # exchange then shares account_info, which loads (and reloads) it.
            self.exchange = Exchange(
                account, base_url, meta=_EMPTY_META, account_address=main_addr,
                spot_meta=_EMPTY_SPOT_META, timeout=HTTP_TIMEOUT_SEC,
            )
            self.exchange.info = self.account_info
            mode = "agent->main" if config.HL_MAIN_ADDRESS else "single-key"
            logger.info(
                "Exchange client initialised on %s (%s): signer=%s main=%s",
                "testnet" if testnet else "mainnet",
                mode, agent_addr, main_addr,
            )

        # Perp universe of the trading network: coin -> szDecimals/maxLeverage/...
        self._universe: Dict[str, dict] = {}
        self._universe_expires: float = 0.0
        # Leverage already applied per coin in this session.
        self._leverage: Dict[str, int] = {}
        self._account_mode: str = ""
        self._account_mode_expires: float = 0.0
        # Seconds our clock is ahead of the exchange's, as of the last position
        # read. None = unknown.
        self.clock_offset: Optional[float] = None

    # ------------------------------------------------------------------
    # Resilient Info construction
    # ------------------------------------------------------------------

    @staticmethod
    def _init_info_with_retries(url: str, session, max_retries: int = 3):
        """Construct Info() with retries for transient DNS/network failures.

        The HL SDK's Info() constructor calls spotMeta() synchronously at
        init time. A single DNS hiccup (macOS mDNSResponder flake, Wi-Fi
        transition) would previously kill the whole app. Now we retry,
        and if everything fails, return an Info without metadata: its calls
        go to the network individually and recover when it returns.
        """
        import time as _t
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries):
            try:
                info = Info(url, skip_ws=True, timeout=HTTP_TIMEOUT_SEC)
                info.session = session
                return info
            except Exception as exc:
                last_exc = exc
                wait = 2 ** attempt  # 1s, 2s, 4s
                logger.warning(
                    "Info() init attempt %d/%d failed: %s — retrying in %ds",
                    attempt + 1, max_retries, exc, wait,
                )
                _t.sleep(wait)

        logger.error(
            "Info() init failed after %d retries (%s). Continuing in "
            "degraded mode — network calls will retry individually.",
            max_retries, last_exc,
        )
        stub = Info(
            url, skip_ws=True, meta=_EMPTY_META, spot_meta=_EMPTY_SPOT_META,
            timeout=HTTP_TIMEOUT_SEC,
        )
        stub.session = session
        stub.name_to_coin = _SelfNamed()
        return stub

    # ------------------------------------------------------------------
    # Trading-network metadata
    # ------------------------------------------------------------------

    def _load_universe(self) -> Dict[str, dict]:
        """Perp metadata of the trading network, refreshed hourly (blocking)."""
        if self._universe and time.time() < self._universe_expires:
            return self._universe
        try:
            meta = self.account_info.meta()
            universe = {asset["name"]: asset for asset in meta["universe"]}
            if not universe:
                raise ValueError("empty universe")
            self.account_info.set_perp_meta(meta, 0)
            self._universe = universe
            self._universe_expires = time.time() + 3600
        except Exception as exc:
            if not self._universe:
                raise ExchangeUnavailable(f"metadata unavailable: {str(exc)[:120]}") from exc
            logger.warning("Metadata refresh failed, keeping the old copy: %s", exc)
            self._universe_expires = time.time() + 60
        return self._universe

    async def tradeable_coins(self) -> Set[str]:
        """Coins listed and not delisted on the trading network."""
        universe = await asyncio.to_thread(self._load_universe)
        return {c for c, asset in universe.items() if not asset.get("isDelisted")}

    def _sz_decimals(self, coin: str) -> int:
        info = self.account_info
        if coin not in info.coin_to_asset:
            self._load_universe()
        if coin not in info.coin_to_asset:
            raise ValueError(f"{coin} is not listed on the trading network")
        return info.asset_to_sz_decimals[info.coin_to_asset[coin]]

    # ------------------------------------------------------------------
    # Price / size formatting
    # ------------------------------------------------------------------

    def format_price(self, price: float, coin: str) -> float:
        """Round to a valid perp price: at most 5 significant figures and
        6 - szDecimals decimals; integers are always valid."""
        significant = 4 - math.floor(math.log10(price))
        return round(float(price), max(0, min(significant, 6 - self._sz_decimals(coin))))

    def format_size(self, size: float, coin: str) -> float:
        """Round DOWN to the lot size, so a size never exceeds its limit."""
        lots = 10 ** self._sz_decimals(coin)
        # The epsilon keeps an exact lot count that float noise left just below.
        return math.floor(size * lots + 1e-6) / lots

    # ------------------------------------------------------------------
    # Market data (read via mainnet Info)
    # ------------------------------------------------------------------
    #
    # Market-data reads absorb 429 (rate limit) errors at this layer and
    # return an empty/None sentinel. This prevents the noisy multi-kilobyte
    # header dump that HL's SDK puts into its exception when CloudFront
    # rate-limits us. Callers get a clean empty result and log a short
    # message; the _rate_limited_until timestamp forces subsequent
    # market-data calls in the next 60 seconds to short-circuit without
    # hitting the network, so one 429 doesn't immediately cause 5 more.
    # Account reads, closes and cancels must NOT consult it: "unknown" would
    # look like "no position" and block exits.

    _rate_limited_until: float = 0.0

    def _is_rate_limited(self) -> bool:
        return time.time() < self._rate_limited_until

    def _note_rate_limit(self, seconds: float = 60.0) -> None:
        """Mark the client as rate-limited for the next *seconds* seconds."""
        self._rate_limited_until = max(
            self._rate_limited_until, time.time() + seconds
        )

    @staticmethod
    def _is_429(exc: BaseException) -> bool:
        """Detect a 429 in the many shapes HL's SDK wraps errors in."""
        # The SDK raises a tuple-like error where the first element is
        # the HTTP status code. We also check string form as a fallback.
        try:
            if exc.args and isinstance(exc.args[0], (tuple, list)):
                status = exc.args[0][0]
                if status == 429:
                    return True
        except Exception:
            pass
        msg = str(exc)
        return msg.startswith("(429,") or " 429 " in msg or "429," in msg

    async def get_prices(self) -> Dict[str, float]:
        """Return {coin: mid_price} for every listed perpetual, or {} on rate-limit."""
        if self._is_rate_limited():
            return {}
        try:
            raw = await asyncio.to_thread(self.info.all_mids)
            return {k: float(v) for k, v in raw.items()}
        except Exception as exc:
            if self._is_429(exc):
                self._note_rate_limit(60.0)
                # Raise a small, clean exception so the caller's log isn't
                # flooded with header dumps. Callers catch Exception so this
                # still takes the error path.
                raise RuntimeError("HL rate-limited (429) — backing off 60s") from None
            raise

    async def get_meta_and_asset_ctxs(self) -> dict:
        """
        Returns the meta + per-asset context (funding, OI, oracle prices).
        The SDK exposes this through ``info.meta_and_asset_ctxs()``.
        Returns {} on rate-limit so callers can treat "no fresh data"
        and "rate limited" the same way.
        """
        if self._is_rate_limited():
            return {}
        try:
            return await asyncio.to_thread(self.info.meta_and_asset_ctxs)
        except Exception as exc:
            if self._is_429(exc):
                self._note_rate_limit(60.0)
                return {}
            raise

    # ------------------------------------------------------------------
    # Account state (trading network). Unknown is always an exception.
    # ------------------------------------------------------------------

    async def _account_read(self, call: Callable, *args) -> Any:
        try:
            return await asyncio.to_thread(call, *args)
        except Exception as exc:
            # The SDK puts all response headers in its exceptions; keep it short.
            raise ExchangeUnavailable(f"account read failed: {str(exc)[:120]}") from exc

    def _require_address(self) -> str:
        if not self.address:
            raise ExchangeUnavailable("no trading account configured")
        return self.address

    async def get_open_positions(self) -> Dict[str, dict]:
        """{coin: {"szi": signed size, "entry_px": price}}; raises if unknown."""
        return (await self._read_positions())[0]

    async def _read_positions(self) -> Tuple[Dict[str, dict], Optional[float]]:
        """The open positions and the exchange's time; measures clock_offset."""
        asked = time.time()
        state = await self._account_read(self.account_info.user_state, self._require_address())
        answered = time.time()
        try:
            positions = {}
            for entry in state["assetPositions"]:
                pos = entry["position"]
                szi = float(pos["szi"])
                if szi:
                    positions[pos["coin"]] = {
                        "szi": szi, "entry_px": float(pos.get("entryPx") or 0),
                    }
            now = state["time"] / 1000 if "time" in state else None
            # The answer was made between asking and receiving it; only what lies
            # outside of that is certainly the clock's fault.
            self.clock_offset = (
                None if now is None else max(asked - now, min(0.0, answered - now))
            )
            return positions, now
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed account state: {exc!r}") from exc

    async def get_equity(self) -> Tuple[float, float]:
        """(equity, available) in USDC; raises if unknown.

        Unified and portfolio-margin accounts keep the whole balance in the spot
        clearinghouse, and the docs call the perp state "not meaningful" there.
        The spot USDC total already includes unrealised perp PnL: on live
        testnet accounts it moves 1:1 with unrealizedPnl while no trade happens.
        Adding PnL on top would count it twice.
        """
        address = self._require_address()
        if time.time() >= self._account_mode_expires:
            self._account_mode = await self._account_read(
                self.account_info.query_user_abstraction_state, address
            )
            self._account_mode_expires = time.time() + 300
        mode = self._account_mode
        try:
            if mode in ("unifiedAccount", "portfolioMargin"):
                spot = await self._account_read(self.account_info.spot_user_state, address)
                usdc = next((b for b in spot["balances"] if b["token"] == 0), None)
                if usdc is None:
                    return 0.0, 0.0
                equity = float(usdc["total"])
                # Portfolio margin reports a negative hold (borrowing power).
                available = min(equity, equity - float(usdc["hold"]))
                for token, amount in spot.get("tokenToAvailableAfterMaintenance") or []:
                    if token == 0:
                        available = min(available, float(amount))
            elif mode in ("default", "disabled", "dexAbstraction"):
                state = await self._account_read(self.account_info.user_state, address)
                summary = state["marginSummary"]
                equity = float(summary["accountValue"])
                available = equity - float(summary["totalMarginUsed"])
            else:
                self._account_mode_expires = 0.0
                raise ExchangeUnavailable(f"unknown account mode: {mode!r}")
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed account state: {exc!r}") from exc
        return equity, max(0.0, available)

    async def get_exchange_prices(self) -> Dict[str, float]:
        """{coin: mid} on the trading network. Use for execution and stops."""
        raw = await self._account_read(self.account_info.all_mids)
        try:
            return {k: float(v) for k, v in raw.items()}
        except (AttributeError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed prices: {exc!r}") from exc

    async def get_open_orders(self) -> List[dict]:
        """All open orders, trigger orders included; raises if unknown."""
        orders = await self._account_read(
            self.account_info.frontend_open_orders, self._require_address()
        )
        if not isinstance(orders, list):
            raise ExchangeUnavailable("malformed open orders")
        return orders

    async def get_order(self, oid: Any) -> Optional[dict]:
        """{"status", "oid", "time", "size", "filled"} of one order, looked up by oid
        or cloid. None if the exchange does not know it (yet, or any more: it
        forgets old orders); raises if unknown."""
        answer = await self._account_read(
            self.account_info.query_order_by_oid, self._require_address(), oid
        )
        try:
            if answer["status"] == "unknownOid":
                return None
            order = answer["order"]["order"]
            size = float(order["origSz"])
            return {
                "status": answer["order"]["status"], "oid": order["oid"],
                "time": order["timestamp"], "size": size,
                # sz is what never filled, also for a cancelled or rejected order.
                "filled": size - float(order["sz"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed order status: {exc!r}") from exc

    async def get_funding(self, coin: str, since_ms: float, until_ms: float) -> float:
        """Net USDC funding received (+) or paid (-) on *coin* in that period."""
        address = self._require_address()
        since, payments = int(since_ms), {}
        while True:
            page = await self._account_read(
                self.account_info.user_funding_history, address, since, int(until_ms)
            )
            try:
                for entry in page:
                    if entry["delta"]["coin"] == coin:
                        payments[entry["time"]] = float(entry["delta"]["usdc"])
                last = max((entry["time"] for entry in page), default=since)
            except (KeyError, TypeError, ValueError) as exc:
                raise ExchangeUnavailable(f"malformed funding: {exc!r}") from exc
            # A full page (500 payments over all coins, oldest first) has more behind it.
            if len(page) < 500 or last <= since:
                return sum(payments.values())
            since = last

    async def _get_fills(self, since_ms: float) -> List[dict]:
        fills = await self._account_read(
            self.account_info.user_fills_by_time, self._require_address(), int(since_ms)
        )
        if not isinstance(fills, list):
            raise ExchangeUnavailable("malformed fills")
        return fills

    async def get_closing_fills(self, coin: str, since_ms: float) -> List[dict]:
        """Fills that closed or reduced *coin* since then, oldest first.

        closedPnl is as reported by Hyperliquid: before fees. Of a fill that
        flips the position, only the closing part is returned.
        """
        closing = []
        fills = await self._get_fills(since_ms)
        try:
            for f in fills:
                start, sz = float(f["startPosition"]), float(f["sz"])
                reduces = start > 0 if f["side"] == "A" else start < 0
                if f["coin"] != coin or not reduces or sz <= 0:
                    continue
                closed = min(sz, abs(start))
                closing.append({
                    "px": float(f["px"]), "sz": closed,
                    "closedPnl": float(f["closedPnl"]),
                    "fee": float(f["fee"]) * closed / sz,
                    "oid": f["oid"], "id": str(f["tid"]), "time": int(f["time"]),
                })
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed fills: {exc!r}") from exc
        return sorted(closing, key=lambda f: f["time"])

    # ------------------------------------------------------------------
    # Order placement (via testnet Exchange)
    # ------------------------------------------------------------------

    def _require_exchange(self):
        if self.exchange is None:
            raise RuntimeError(
                "Exchange client not initialised — provide a private key."
            )

    def _apply_leverage(self, coin: str) -> None:
        """Set min(MAX_LEVERAGE, coin max) once per coin; raises on failure."""
        asset = self._load_universe().get(coin)
        if asset is None or asset.get("isDelisted"):
            raise ValueError(f"{coin} is not tradeable on the trading network")
        leverage = max(1, min(int(config.MAX_LEVERAGE), int(asset["maxLeverage"])))
        if self._leverage.get(coin) == leverage:
            return
        result = self.exchange.update_leverage(
            leverage, coin, is_cross=not asset.get("onlyIsolated", False)
        )
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise RuntimeError(f"could not set {coin} leverage to {leverage}x: {result}")
        self._leverage[coin] = leverage

    async def resolve_entry(
        self, coin: str, cloid: str, created_at: float, is_buy: bool
    ) -> Optional[TradeResult]:
        """The fill of an entry order whose reply was lost, or None if it did not
        fill and never will. Raises ExchangeUnavailable while neither is certain.
        The result's timestamp is when it filled, on the exchange's clock.
        """
        # Before the other requests: their answers are at least as new as this.
        positions, now = await self._read_positions()
        order = await self.get_order(cloid)
        # created_at is our own clock, which may be off. The cloid identifies the
        # fills, so without an order to date them simply look far back.
        fills = await self._get_fills(order["time"] - 1000 if order else (created_at - 86400) * 1000)
        try:
            ours = [
                f for f in fills
                if f["coin"] == coin
                and (f.get("cloid") == cloid or (order and f["oid"] == order["oid"]))
            ]
            size = sum(float(f["sz"]) for f in ours)
            notional = sum(float(f["px"]) * float(f["sz"]) for f in ours)
            fee = sum(float(f["fee"]) for f in ours)
            filled_at = min((f["time"] for f in ours), default=0) / 1000
        except (KeyError, TypeError, ValueError) as exc:
            raise ExchangeUnavailable(f"malformed fills: {exc!r}") from exc

        if order is None and not ours:
            # The order's expiry was computed from our clock but is enforced by
            # the exchange's, so only the latter tells whether it has passed.
            if now is None or now <= created_at + ENTRY_EXPIRY_SEC + EXPIRY_MARGIN_SEC:
                raise ExchangeUnavailable(f"{coin} entry order not seen yet, may still arrive")
            if positions.get(coin, {}).get("szi", 0.0) * (1 if is_buy else -1) > 0:
                raise ExchangeUnavailable(
                    f"{coin} entry order not found, but there is a position in its "
                    "direction; close it by hand if it is not ours"
                )
        if order and order["status"] in ("open", "triggered"):
            raise ExchangeUnavailable(f"{coin} entry order is still being matched")
        if order and size < order["filled"] - 1e-9:
            raise ExchangeUnavailable(f"{coin} entry order filled, but not all fills are visible")
        if not ours:
            return None
        result = _filled(notional / size, round(size, 8), ours[0]["oid"], fee=fee)
        result.timestamp = filled_at
        return result

    async def place_market_order(
        self,
        coin: str,
        side: str,
        size: float,
        cloid: Optional[str] = None,
        before_send: Optional[Callable[[], Optional[str]]] = None,
    ) -> TradeResult:
        """
        Open or add to a position with an aggressive limit (IOC) order at
        SLIPPAGE_PCT from the trading network's mid price.

        *side* is ``"buy"`` or ``"sell"`` (SDK convention). *before_send* runs
        right before the order is posted; the reason it returns aborts it.
        Raises OrderOutcomeUnknown if the reply is lost: settle it with
        resolve_entry().
        """
        self._require_exchange()
        is_buy = side.lower() in ("buy", "long")
        # From the start of the call, not of the post: resolve_entry() counts from
        # the caller's record, which it made just before calling.
        expires_after = int((time.time() + ENTRY_EXPIRY_SEC) * 1000)
        try:
            sz = await asyncio.to_thread(self.format_size, size, coin)
            if sz <= 0:
                return _failed(f"Size {size} is below one lot of {coin}")
            await asyncio.to_thread(self._apply_leverage, coin)
            prices = await self.get_exchange_prices()
            limit_px = await asyncio.to_thread(
                self._market_limit, prices, coin, is_buy, config.SLIPPAGE_PCT
            )
            # The SDK's expiry is instance-wide, and exits must never expire. The
            # copy shares the wallet and the connection.
            entry_exchange = copy.copy(self.exchange)
            entry_exchange.set_expires_after(expires_after)
            order_id = Cloid.from_str(cloid) if cloid else Cloid.from_int(secrets.randbits(128))
            abort = before_send() if before_send else None
        except Exception as exc:
            logger.exception("Entry blocked for %s", coin)
            return _failed(f"Entry blocked: {str(exc)[:200]}")
        if abort:
            return _failed(abort)

        try:
            result = await asyncio.to_thread(
                entry_exchange.order, coin, is_buy, sz, limit_px,
                {"limit": {"tif": "Ioc"}}, cloid=order_id,
            )
        except Exception as exc:
            logger.exception("Reply to the %s entry order was lost", coin)
            raise OrderOutcomeUnknown(f"{coin} order: {str(exc)[:200]}") from exc
        return await self._fill_or_failure(coin, result)

    def _market_limit(
        self, prices: Dict[str, float], coin: str, is_buy: bool, slippage: float
    ) -> float:
        """Limit price of a market-like order."""
        mid = prices.get(coin, 0.0)
        if not mid > 0:
            raise ExchangeUnavailable(f"no price for {coin}")
        return self.format_price(mid * (1 + slippage if is_buy else 1 - slippage), coin)

    async def _fill_or_failure(self, coin: str, result: Any) -> TradeResult:
        """Success only for a confirmed fill with a real price and size, failure
        only for a refusal; anything else raises OrderOutcomeUnknown."""
        status = order_status(result)
        if isinstance(status, dict) and "error" in status:
            return _failed(str(status["error"]))
        if isinstance(status, dict) and "filled" in status:
            fill = status["filled"]
            price, size = float(fill.get("avgPx") or 0), float(fill.get("totalSz") or 0)
            if price > 0 and size > 0:
                return _filled(price, size, fill.get("oid", ""))
        elif isinstance(status, dict) and "resting" in status:
            # An IOC must not rest. If it does, it must not fill behind our back.
            await self.cancel_all_orders(coin, [status["resting"]["oid"]])
        raise OrderOutcomeUnknown(f"{coin} order: no confirmed fill: {str(status)[:200]}")

    async def place_trigger_order(
        self,
        coin: str,
        side: str,
        size: float,
        trigger_price: float,
        is_tp: bool = False,
    ) -> dict:
        """
        Place a native TP or SL trigger order on HyperLiquid.

        The SDK's ``order`` method accepts ``order_type`` with trigger info.
        *side* should be the closing side ("sell" to close a long, etc.).
        """
        self._require_exchange()
        is_buy = side.lower() in ("buy", "long")

        # For TP on a long we trigger above (tp), for SL on a long we trigger below (sl)
        tpsl = "tp" if is_tp else "sl"

        try:
            sz = await asyncio.to_thread(self.format_size, size, coin)
            trigger_px = self.format_price(trigger_price, coin)
            limit_px = self.format_price(
                trigger_price * (1 + TRIGGER_SLIPPAGE_PCT if is_buy else 1 - TRIGGER_SLIPPAGE_PCT),
                coin,
            )
            order_type = {
                "trigger": {
                    "triggerPx": trigger_px,
                    "isMarket": True,
                    "tpsl": tpsl,
                }
            }
            result = await asyncio.to_thread(
                self.exchange.order,
                coin,
                is_buy,
                sz,
                limit_px,
                order_type,
                reduce_only=True,
            )
            logger.info("Trigger order result: %s", result)
            return result
        except Exception as exc:
            logger.exception("place_trigger_order failed")
            return {"status": "error", "error": str(exc)}

    async def close_position(self, coin: str) -> TradeResult:
        """Close our entire position in *coin* via a market order."""
        self._require_exchange()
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
            result = await asyncio.to_thread(
                self.exchange.order, coin, is_buy, abs(position["szi"]), limit_px,
                {"limit": {"tif": "Ioc"}}, reduce_only=True,
            )
            return await self._fill_or_failure(coin, result)
        except Exception as exc:
            # Also a lost reply: the next attempt reads the position again.
            logger.exception("close_position failed for %s", coin)
            return _failed(str(exc)[:200])

    async def cancel_all_orders(self, coin: str, oids: Optional[List[int]] = None) -> bool:
        """Cancel every open order for *coin*, or only *oids*. True if none is left."""
        self._require_exchange()
        try:
            if oids is None:
                oids = [o["oid"] for o in await self.get_open_orders() if o.get("coin") == coin]
            requests = [{"coin": coin, "oid": oid} for oid in oids]
            if not requests:
                return True
            await asyncio.to_thread(self._sz_decimals, coin)  # SDK needs the metadata
            result = await asyncio.to_thread(self.exchange.bulk_cancel, requests)
            statuses = result["response"]["data"]["statuses"] if result.get("status") == "ok" else [result]
            # An order that is already cancelled or filled is as good as cancelled.
            failed = [
                s for s in statuses
                if s != "success" and "already canceled, or filled" not in str(s)
            ]
            if failed or len(statuses) != len(requests):
                logger.error("Cancel failed for %s: %s", coin, result)
                return False
            return True
        except Exception:
            logger.exception("cancel_all_orders failed for %s", coin)
            return False
