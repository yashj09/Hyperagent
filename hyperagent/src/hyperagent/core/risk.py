"""
Risk manager for HyperAgent.

Handles:
  - Software stops: trailing, hard stop-loss and take-profit
  - Native HL trigger order placement (as backup TP/SL)
  - Closing positions and booking their PnL net of fees
  - Syncing tracked positions with the exchange
  - Daily loss limit tracking
  - Position size limits
"""

import asyncio
import logging
import time
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple, Union

from hyperagent import config
from hyperagent.core.ai_limits import (
    AI_STRATEGY_KEY,
    MAX_HOLD_HOURS,
    check_tighten_stop,
)
from hyperagent.core.state import AgentState, ActivePosition, Signal, TradeRecord
from hyperagent.core.client import TAKER_FEE_RATE, HyperLiquidClient, order_error, order_status

logger = logging.getLogger(__name__)

# Sizes are decimals with at most 5 places; anything below this is float noise.
SIZE_EPS = 1e-9
# HL rejects orders below $10 notional; the margin covers price moves.
MIN_ORDER_USD = 12.0
# An order this new may be missing from the exchange's answer only because the
# API lags behind.
FRESH_ORDER_SEC = 30
# One answer without a position may just be lagging. Unless fills prove it, the
# position counts as gone only after this many of them, over at least this long.
MISSING_READS = 3
MISSING_SEC = 120
# How long to look for the fills of a close booked by estimate.
FILLS_WAIT_SEC = 3600
# entry_time is our clock and may be off by about as much as entries tolerate.
ENTRY_TIME_MARGIN_SEC = 15
# Wait between attempts to close a position, doubling after every failure.
CLOSE_RETRY_MIN_SEC = 3
CLOSE_RETRY_MAX_SEC = 60


class RiskManager:
    """Monitors open positions and enforces risk rules."""

    def __init__(self, client: HyperLiquidClient, state: AgentState, recorder=None):
        self.client = client
        self.state = state
        self.recorder = recorder
        # Positions whose close failed or filled only partly, by coin, with the
        # exit's tag and reason. check_trailing_stops() retries until confirmed.
        self._pending_exits: Dict[str, Tuple[ActivePosition, str, str]] = {}
        # By coin: position, exit reasons that failed so far, wait in seconds and
        # monotonic time of the next attempt.
        self._backoff: Dict[str, Tuple[ActivePosition, Set[str], float, float]] = {}
        # Last accepted native stop by coin: position, order id, monotonic time.
        self._native_stops: Dict[str, Tuple[ActivePosition, Optional[int], float]] = {}
        # Position reads that lacked something, and monotonic time of the first: by
        # coin, (part of) a tracked position; by order id, the position of a trigger.
        self._missing: Dict[Union[str, int], Tuple[int, float]] = {}

    # ------------------------------------------------------------------
    # Position lifecycle
    # ------------------------------------------------------------------

    async def on_position_opened(self, position: ActivePosition) -> bool:
        """
        Called right after a new position is opened.
        Places native SL and TP trigger orders on HL as a safety net
        (in case the software trailing-stop loop is interrupted).

        Returns True only if the exchange accepted the STOP-LOSS. On False the
        position is unprotected and the caller must close it.
        """
        if not await self._place_native_stop(position):
            return False
        # TP can stay the same — we WANT TP to fire if software loop is down
        await self._place_native(position, position.take_profit_price, is_tp=True)
        return True

    async def _place_native_stop(self, position: ActivePosition) -> Optional[bool]:
        """Native stops are placed WIDER than software stops by
        config.NATIVE_STOP_WIDEN_MULT so the software trailing loop gets the
        first chance to exit; the native order is disaster recovery only.

        The distance is measured from the price the software stop was set from,
        which is not the entry price of an adopted position, nor the current
        price of an older one.
        """
        return await self._place_native(position, self._native_stop_price(position), is_tp=False)

    @staticmethod
    def _native_stop_price(position: ActivePosition) -> float:
        # AI trader places exact exchange stops without widening so the 3%
        # risk-per-trade limit is strictly enforced on the exchange itself.
        if position.signal and position.signal.strategy == AI_STRATEGY_KEY:
            return position.stop_loss_price
        sign = 1 if position.side == "long" else -1
        sl_pct = position.signal.stop_loss_pct or config.INITIAL_STOP_PCT
        base = position.stop_loss_price / (1 - sign * sl_pct)
        # A very wide stop must not go negative: at most halfway from it to zero.
        native_pct = min(sl_pct * config.NATIVE_STOP_WIDEN_MULT, (1 + sl_pct) / 2)
        return base * (1 - sign * native_pct)

    async def _place_native(
        self, position: ActivePosition, price: float, is_tp: bool
    ) -> Optional[bool]:
        """Place one native trigger, retrying once. True if really accepted,
        False if the exchange refused it, None if we do not know."""
        kind = "TP" if is_tp else "SL"
        error: Optional[str] = None
        refused = False
        for _ in range(2):
            try:
                result = await self.client.place_trigger_order(
                    coin=position.coin,
                    side="sell" if position.side == "long" else "buy",
                    size=position.size,
                    trigger_price=price,
                    is_tp=is_tp,
                )
                error, status = order_error(result), order_status(result)
                refused = isinstance(status, dict) and "error" in status
            except Exception as exc:
                logger.exception("Native %s placement failed", kind)
                error, refused = str(exc), False
            if error is None:
                if not is_tp:
                    oid = status.get("resting", {}).get("oid") if isinstance(status, dict) else None
                    self._native_stops[position.coin] = (position, oid, time.monotonic())
                self.state.add_log(
                    f"[RISK] Native {kind} placed for {position.coin} @ ${price:,.6g}"
                )
                return True
        self.state.add_log(
            f"[RISK] Native {kind} {'REJECTED' if refused else 'NOT CONFIRMED'} "
            f"for {position.coin}: {error}"
        )
        return False if refused else None

    # ------------------------------------------------------------------
    # Software stops (called every STOP_LOSS_POLL_INTERVAL seconds)
    # ------------------------------------------------------------------

    async def check_trailing_stops(self) -> List[str]:
        """
        Close every position whose current price breached its hard stop,
        trailing stop or take-profit, and retry exits that did not complete.

        Returns a list of human-readable log messages for the TUI.
        """
        messages, exits = self.find_exits()
        return messages + await self.close_all(exits)

    def find_exits(self) -> Tuple[List[str], List[Tuple[ActivePosition, str, str]]]:
        """The closes that are due now, for close_all(), and their log messages."""
        messages: List[str] = []
        exits: List[Tuple[ActivePosition, str, str]] = []

        with self.state._lock:
            for pos in self.state.positions:
                if pos.coin in self.state.closing:
                    continue
                if self.state.drawdown_stopped and not self._backing_off(pos, "drawdown_stop"):
                    exits.append((pos, "RISK", "drawdown_stop"))
                    continue
                reason = self._exit_reason(pos)
                if reason and not self._backing_off(pos, reason):
                    if reason == "take_profit":
                        label = "TAKE-PROFIT"
                    elif reason == "max_hold_time":
                        label = "TIME-LIMIT"
                    else:
                        label = "STOP-LOSS"
                    messages.append(
                        f"[{label} TRIGGERED] {pos.coin} {pos.side.upper()} "
                        f"{reason.replace('_', ' ')} hit @ ${pos.current_price:,.6g}"
                    )
                    exits.append((pos, "RISK", reason))
                    continue
                pending = self._pending_exits.get(pos.coin)
                if pending and pending[0] is pos and not self._backing_off(pos, pending[2]):
                    exits.append(pending)

        return messages, exits

    @staticmethod
    def _exit_reason(pos: ActivePosition, now: Optional[float] = None) -> Optional[str]:
        # Hard time limit is enforced in code independently of the AI thread or API.
        is_ai = bool(pos.signal and pos.signal.strategy == AI_STRATEGY_KEY)
        max_hold = pos.max_hold_seconds
        if is_ai:
            cap = MAX_HOLD_HOURS * 3600.0
            max_hold = min(max_hold, cap) if max_hold > 0 else cap
        if max_hold > 0 and pos.entry_time > 0:
            ts = time.time() if now is None else now
            if ts - pos.entry_time >= max_hold:
                return "max_hold_time"

        price = pos.current_price
        if price <= 0:
            return None
        # Mirror a short's prices so that both sides read like a long.
        sign = 1 if pos.side == "long" else -1
        if pos.stop_loss_price > 0 and sign * price <= sign * pos.stop_loss_price:
            return "stop_loss"
        if pos.trailing_stop_price > 0 and sign * price <= sign * pos.trailing_stop_price:
            return "trailing_stop"
        if pos.take_profit_price > 0 and sign * price >= sign * pos.take_profit_price:
            return "take_profit"
        return None

    # ------------------------------------------------------------------
    # The one close path
    # ------------------------------------------------------------------

    def _is_tracked(self, pos: ActivePosition) -> bool:
        with self.state._lock:
            return any(p is pos for p in self.state.positions)

    def _claim(self, pos: ActivePosition) -> bool:
        """Reserve a tracked position's coin for one close at a time."""
        with self.state._lock:
            if pos.coin in self.state.closing or not self._is_tracked(pos):
                return False
            self.state.closing.add(pos.coin)
            return True

    def _release(self, pos: ActivePosition) -> None:
        with self.state._lock:
            self.state.closing.discard(pos.coin)

    def _backing_off(self, pos: ActivePosition, reason: str) -> bool:
        """True while a close that failed for this same reason has to wait."""
        last = self._backoff.get(pos.coin)
        return bool(
            last and last[0] is pos and reason in last[1] and time.monotonic() < last[3]
        )

    async def close_positions(
        self, positions: List[ActivePosition], tag: str, reason: str
    ) -> List[str]:
        """Close tracked positions, always together with their pair siblings.

        A trade is recorded and its native stops are cancelled only after the
        exchange confirmed the fill. If it did not, the position stays tracked
        and protected, and check_trailing_stops() retries the close.
        """
        return await self.close_all([(pos, tag, reason) for pos in positions])

    async def close_all(self, exits: List[Tuple[ActivePosition, str, str]]) -> List[str]:
        """close_positions() with a tag and reason for each."""
        messages: List[str] = []
        targets = list(exits)
        pair_tags = {pos.pair_id: tag for pos, tag, _ in exits if pos.pair_id}
        with self.state._lock:
            for pos in self.state.positions:
                if pos.pair_id in pair_tags and not any(pos is t[0] for t in targets):
                    tag = pair_tags[pos.pair_id]
                    if self._backing_off(pos, "pair_sibling"):
                        continue
                    targets.append((pos, tag, "pair_sibling"))
                    messages.append(
                        f"[{tag}] Closing pair sibling {pos.coin} {pos.side.upper()}"
                    )
            targets = [t for t in targets if not self._backing_off(t[0], t[2])]

        # Side by side: one slow or failing close must not hold up the others.
        return messages + list(await asyncio.gather(*(self._close_one(*t) for t in targets)))

    async def _close_one(self, pos: ActivePosition, tag: str, reason: str) -> str:
        if not self._claim(pos):
            return f"[{tag}] {pos.coin} is already closed or being closed"
        try:
            return await self._close_claimed(pos, tag, reason)
        except Exception as exc:
            logger.exception("Failed to close position %s", pos.coin)
            return self._keep_open(pos, tag, reason, str(exc))
        finally:
            self._release(pos)

    def _keep_open(self, pos: ActivePosition, tag: str, reason: str, error: Optional[str]) -> str:
        with self.state._lock:
            self._pending_exits[pos.coin] = (pos, tag, reason)
            last = self._backoff.get(pos.coin)
            reasons, wait = {reason}, CLOSE_RETRY_MIN_SEC
            if last and last[0] is pos:
                reasons |= last[1]
                wait = min(2 * last[2], CLOSE_RETRY_MAX_SEC)
            self._backoff[pos.coin] = (pos, reasons, wait, time.monotonic() + wait)
        return f"[{tag}] ERROR closing {pos.coin}: {error} — still open, retrying in {wait:g}s"

    async def _close_claimed(self, pos: ActivePosition, tag: str, reason: str) -> str:
        result = await self.client.close_position(pos.coin)
        if result.already_flat:
            fills = await self._fills_since_entry(pos)
            settled = self._settle_exchange_close(pos, pos.size, fills, tag)
            if self._is_tracked(pos):
                return self._keep_open(pos, tag, reason, settled or result.error_message)
            return settled + await self._cancel_leftovers(pos.coin)
        self._missing.pop(pos.coin, None)
        if not result.success:
            return self._keep_open(pos, tag, reason, result.error_message)

        size = min(result.executed_size, pos.size)
        fee = result.fee * size / result.executed_size
        liq_penalty = getattr(result, "liquidation_penalty", 0.0) * size / result.executed_size
        trade_id = pos.trade_id
        close_side = "sell" if pos.side == "long" else "buy"
        pnl = self._book_close(
            pos, size, result.executed_price, fee, reason, order_id=result.order_id,
            liquidation_penalty=liq_penalty,
        )
        # Never block or delay exits on recording.
        if self.recorder is not None:
            fill_id = result.fill_id or (
                f"close:{result.order_id}:{pos.coin}:{size}:{result.executed_price}:{result.timestamp}"
                if result.order_id
                else f"close:{trade_id}:{pos.coin}:{size}:{result.executed_price}:{result.timestamp}"
            )
            gross = self._calculate_pnl_values(pos.side, pos.entry_price, result.executed_price, size)
            self.recorder.record(
                "order",
                state=self.state,
                coin=pos.coin,
                strategy=pos.signal.strategy if pos.signal else None,
                direction="SHORT" if close_side == "sell" else "LONG",
                reason=reason,
                prices={pos.coin: result.executed_price},
                spread=getattr(result, "spread", None),
                trade_id=trade_id,
                extra={"side": close_side, "size": size, "reduce_only": True, "order_id": result.order_id},
            )
            self.recorder.record_fill_once(
                fill_id,
                coin=pos.coin,
                side=close_side,
                size=size,
                price=result.executed_price,
                fee=fee,
                closed_pnl=gross,
                liquidation_penalty=liq_penalty,
                is_entry=False,
                order_id=result.order_id,
                trade_id=trade_id,
                strategy=pos.signal.strategy if pos.signal else None,
                direction=pos.side.upper(),
                reason=reason,
                spread=getattr(result, "spread", None),
                state=self.state,
                timestamp=result.timestamp,
            )
            self.recorder.record(
                "exit",
                state=self.state,
                coin=pos.coin,
                strategy=pos.signal.strategy if pos.signal else None,
                direction=pos.side.upper(),
                reason=reason,
                prices={pos.coin: result.executed_price},
                spread=getattr(result, "spread", None),
                trade_id=trade_id,
                extra={
                    "entry_price": pos.entry_price,
                    "exit_price": result.executed_price,
                    "size": size,
                    "pnl": pnl,
                    "fees": fee + pos.entry_price * size * TAKER_FEE_RATE,
                    "order_id": result.order_id,
                    "plan": pos.plan,
                },
            )
        if self._is_tracked(pos):
            self._backoff.pop(pos.coin, None)  # it does fill, so keep going
            return self._keep_open(
                pos, tag, reason,
                f"only {size:g} filled (PnL: ${pnl:+.2f}), {pos.size:g} left",
            )
        return f"[{tag}] Closed {pos.coin} {pos.side.upper()} ({reason}) — PnL: ${pnl:+.2f}" + (
            await self._cancel_leftovers(pos.coin)
        )

    async def _cancel_leftovers(self, coin: str) -> str:
        """Cancel the triggers of a closed position; "" or a warning suffix."""
        if self._unproven(coin):
            return f" — keeping its stops, no {coin} entries until fills confirm it"
        try:
            if await self.client.cancel_all_orders(coin):
                return ""
        except Exception:  # the close itself is booked and must not look failed
            logger.exception("Cancelling leftovers failed for %s", coin)
        self._hold_entries(coin)
        return f" — WARNING: {coin} orders not cancelled, sync will retry"

    def _hold_entries(self, coin: str) -> None:
        """Restart the coin's cooldown: a new position would inherit the old
        triggers and be closed at the previous trade's levels."""
        with self.state._lock:
            self.state.last_trade_time[coin] = time.time()

    async def _fills_since_entry(self, pos: Union[ActivePosition, TradeRecord]) -> List[dict]:
        since = pos.entry_time - ENTRY_TIME_MARGIN_SEC
        return await self.client.get_closing_fills(pos.coin, int(since * 1000))

    def _unproven(self, coin: str) -> bool:
        """True while a close of *coin* is booked that no fill has proved yet."""
        with self.state._lock:
            return any(t.coin == coin and "fills" in t.unsettled for t in self.state.trade_history)

    def _unbooked(
        self, coin: str, size: float, fills: List[dict]
    ) -> Tuple[float, float, float, float, Dict[str, float]]:
        """Up to *size* of the latest *fills* that no trade record accounts for yet:
        size, notional, gross PnL, fee, and size by fill id."""
        booked: Dict[str, float] = Counter()
        with self.state._lock:
            trades = [t for t in self.state.trade_history if t.coin == coin]
        for t in trades:
            booked.update(t.fills)
        orders = {t.order_id for t in trades}
        left, notional, gross, fee, taken = size, 0.0, 0.0, 0.0, {}
        for f in sorted(fills, key=lambda f: f["time"], reverse=True):
            part = min(f["sz"] - booked[f["id"]], left)
            if part <= SIZE_EPS or str(f["oid"]) in orders:
                continue
            notional += part * f["px"]
            gross += f["closedPnl"] * part / f["sz"]
            fee += f["fee"] * part / f["sz"]
            left -= part
            taken[f["id"]] = part
        return size - left, notional, gross, fee, taken

    def _confirmed_missing(self, key: Union[str, int]) -> bool:
        """Count one more read without it; True if that is enough to believe it."""
        now = time.monotonic()
        reads, first = self._missing.get(key, (0, now))
        self._missing[key] = (reads + 1, first)
        return reads + 1 >= MISSING_READS and now - first >= MISSING_SEC

    def _settle_exchange_close(
        self, pos: ActivePosition, size: float, fills: List[dict], tag: str
    ) -> Optional[str]:
        """Book *size* that the exchange closed (native stop, liquidation, manual).

        What no fill proves may only be missing from a lagging answer: it stays
        tracked until _confirmed_missing(), and is then booked by estimate. None
        if nothing was booked.
        """
        done = []
        proven, notional, gross, fee, taken = self._unbooked(pos.coin, size, fills)
        if proven > SIZE_EPS:
            price = notional / proven
            fill_by_id = {f["id"]: f for f in fills}
            liq_penalty = sum(
                float(fill_by_id[fid].get("liquidation_penalty", 0.0)) * part / fill_by_id[fid]["sz"]
                for fid, part in taken.items()
                if fid in fill_by_id and fill_by_id[fid]["sz"] > 0
            )
            pnl = self._book_close(
                pos, proven, price, fee, "exchange", gross, fills=taken,
                liquidation_penalty=liq_penalty,
            )
            if self.recorder is not None:
                close_side = "sell" if pos.side == "long" else "buy"
                for fid, part in taken.items():
                    f = fill_by_id.get(fid)
                    if not f:
                        continue
                    ratio = part / f["sz"] if f["sz"] > 0 else 1.0
                    self.recorder.record_fill_once(
                        str(fid),
                        coin=pos.coin,
                        side=close_side,
                        size=part,
                        price=float(f["px"]),
                        fee=float(f["fee"]) * ratio,
                        closed_pnl=float(f["closedPnl"]) * ratio,
                        liquidation_penalty=float(f.get("liquidation_penalty", 0.0)) * ratio,
                        is_entry=False,
                        order_id=str(f["oid"]),
                        trade_id=pos.trade_id,
                        strategy=pos.signal.strategy if pos.signal else None,
                        direction=pos.side.upper(),
                        reason=str(f.get("reason") or "exchange"),
                        state=self.state,
                        timestamp=float(f["time"]) / 1000.0,
                    )
                self.recorder.record(
                    "exit",
                    state=self.state,
                    coin=pos.coin,
                    strategy=pos.signal.strategy if pos.signal else None,
                    direction=pos.side.upper(),
                    reason="exchange",
                    prices={pos.coin: price},
                    trade_id=pos.trade_id,
                    extra={
                        "entry_price": pos.entry_price,
                        "exit_price": price,
                        "size": proven,
                        "pnl": pnl,
                        "fees": fee + pos.entry_price * proven * TAKER_FEE_RATE,
                        "liquidation_penalty": liq_penalty,
                        "plan": pos.plan,
                    },
                )
            done.append((proven, price, pnl, ""))
        left = round(size - proven, 8)
        if left > SIZE_EPS and self._confirmed_missing(pos.coin):
            # Most likely the native stop: never assume a better price than that.
            worse = min if pos.side == "long" else max
            price = worse(pos.current_price, self._native_stop_price(pos))
            pnl = self._book_close(
                pos, left, price, left * price * TAKER_FEE_RATE, "exchange", estimated=True
            )
            if self.recorder is not None:
                self.recorder.record(
                    "exit",
                    state=self.state,
                    coin=pos.coin,
                    strategy=pos.signal.strategy if pos.signal else None,
                    direction=pos.side.upper(),
                    reason="exchange_estimated",
                    prices={pos.coin: price},
                    trade_id=pos.trade_id,
                    extra={
                        "entry_price": pos.entry_price,
                        "exit_price": price,
                        "size": left,
                        "pnl": pnl,
                        "estimated": True,
                    },
                )
            done.append((left, price, pnl, " (estimated: fills missing)"))
        return "; ".join(
            f"[{tag}] {pos.coin} {pos.side.upper()} {sz:g} was closed on the exchange "
            f"@ ${price:,.6g} — PnL: ${pnl:+.2f}{note}"
            for sz, price, pnl, note in done
        ) or None

    def _book_close(
        self, pos: ActivePosition, size: float, exit_price: float,
        exit_fee: float, reason: str, gross: Optional[float] = None,
        order_id: Optional[str] = None, fills: Optional[Dict[str, float]] = None,
        estimated: bool = False, liquidation_penalty: float = 0.0,
    ) -> float:
        """Record a confirmed close of *size*, untrack what is gone, return net PnL."""
        if gross is None:
            gross = self._calculate_pnl(pos, exit_price) * size / pos.size
        fees = exit_fee + pos.entry_price * size * TAKER_FEE_RATE  # entries are taker IOC
        pnl = gross - fees - liquidation_penalty
        closed = size >= pos.size - SIZE_EPS
        record = TradeRecord(
            coin=pos.coin, side=pos.side, strategy=pos.signal.strategy,
            entry_price=pos.entry_price, exit_price=exit_price, size=size,
            pnl=pnl, signal=pos.signal, entry_time=pos.entry_time,
            exit_time=time.time(), fees=fees, exit_reason=reason,
            order_id=order_id, fills=fills or {},
            # Looked up by the next sync: nothing may wait for that while other
            # positions need closing.
            unsettled=["fee"] * bool(order_id) + ["fills"] * estimated + ["funding"] * closed,
            trade_id=pos.trade_id,
            plan=pos.plan,
        )
        self.roll_daily()
        with self.state._lock:
            self.state.trade_history.append(record)
            self.state.total_trades += 1
            if pnl > 0:
                self.state.winning_trades += 1
            self.state.daily_pnl += pnl
            if closed:
                self.state.positions = [p for p in self.state.positions if p is not pos]
                self.state.last_trade_time[pos.coin] = record.exit_time
                for tracked in (
                    self._pending_exits, self._backoff, self._native_stops, self._missing
                ):
                    tracked.pop(pos.coin, None)
            else:
                pos.size = round(pos.size - size, 8)
                pos.unrealized_pnl = self._calculate_pnl(pos, pos.current_price)
        return pnl

    async def _settle_costs(self) -> List[str]:
        """Correct booked closes for the real exit fee, for fills that showed up
        late and for the funding received or paid while the position was open."""
        messages = []
        for record in [t for t in list(self.state.trade_history) if t.unsettled]:
            coin, todo, fills, funding = record.coin, record.unsettled, [], 0.0
            funding_pending = False
            try:
                if "fee" in todo or "fills" in todo:
                    fills = await self._fills_since_entry(record)
                if "funding" in todo:
                    has_pending = getattr(self.client, "has_pending_funding", None)
                    if callable(has_pending) and has_pending(
                        coin, int(record.entry_time * 1000), int(record.exit_time * 1000)
                    ):
                        funding_pending = True
                    else:
                        funding = await self.client.get_funding(
                            coin, int(record.entry_time * 1000), int(record.exit_time * 1000)
                        )
            except Exception as exc:
                logger.warning("Costs of the %s close unavailable: %s", coin, exc)
                messages.append(
                    f"[SYNC] {coin} PnL is still without funding or real fees, will retry: {exc}"
                )
                continue

            fee_delta = 0.0
            late_fills: List[Tuple[dict, float]] = []
            with self.state._lock:
                before, keep, change = record.pnl, ["funding"] if funding_pending else [], funding
                entry_fee = record.entry_price * record.size * TAKER_FEE_RATE
                if "fee" in todo:
                    ours = [f for f in fills if str(f["oid"]) == record.order_id]
                    if abs(sum(f["sz"] for f in ours) - record.size) < 1e-6:
                        fees = entry_fee + sum(f["fee"] for f in ours)
                        fee_delta = fees - record.fees
                        change += record.fees - fees
                        record.fees = fees
                if "fills" in todo:
                    size, notional, gross, fee, taken = self._unbooked(coin, record.size, fills)
                    if size >= record.size - SIZE_EPS:
                        fill_by_id = {f["id"]: f for f in fills}
                        late_fills = [(fill_by_id[fid], part) for fid, part in taken.items() if fid in fill_by_id]
                        change += gross - self._calculate_pnl(record, record.exit_price)
                        change += record.fees - (entry_fee + fee)
                        record.fees, record.fills = entry_fee + fee, taken
                        record.exit_price = notional / size
                    elif time.time() - record.exit_time < FILLS_WAIT_SEC:
                        keep.append("fills")
                    else:
                        messages.append(f"[SYNC] No fills found for the {coin} close, estimate kept")
                record.unsettled = keep
                record.pnl += change
                self.state.winning_trades += (record.pnl > 0) - (before > 0)
                if time.strftime("%Y-%m-%d", time.gmtime(record.exit_time)) == self.state.daily_date:
                    self.state.daily_pnl += change
            if self.recorder is not None:
                if abs(fee_delta) > 1e-9:
                    self.recorder.record(
                        "fee_adjustment",
                        state=self.state,
                        coin=coin,
                        trade_id=record.trade_id,
                        extra={
                            "adjustment_id": f"fee:{record.order_id}:{record.exit_time}",
                            "fee_delta": fee_delta,
                        },
                    )
                if late_fills:
                    close_side = "sell" if record.side == "long" else "buy"
                    for f, part in late_fills:
                        ratio = part / f["sz"] if f["sz"] > 0 else 1.0
                        self.recorder.record_fill_once(
                            str(f["id"]),
                            coin=coin,
                            side=close_side,
                            size=part,
                            price=float(f["px"]),
                            fee=float(f["fee"]) * ratio,
                            closed_pnl=float(f["closedPnl"]) * ratio,
                            is_entry=False,
                            order_id=str(f["oid"]),
                            trade_id=record.trade_id,
                            strategy=record.strategy,
                            direction=record.side.upper(),
                            reason="exchange_late_fill",
                            state=self.state,
                            timestamp=float(f["time"]) / 1000.0,
                        )
                if "funding" in todo and abs(funding) > 1e-9 and not hasattr(self.client, "get_funding_events"):
                    self.recorder.record_funding_once(
                        f"trade_funding:{coin}:{record.entry_time}:{record.exit_time}",
                        coin=coin,
                        usdc=funding,
                        funding_rate=0.0,
                        state=self.state,
                        timestamp=record.exit_time,
                    )
            if "fills" in todo and not keep and coin not in self.state.untracked_coins:
                if not any(p.coin == coin for p in list(self.state.positions)):
                    await self._cancel_leftovers(coin)
            if abs(change) >= 0.01:
                messages.append(
                    f"[SYNC] {coin} PnL corrected from ${before:+.2f} to ${record.pnl:+.2f} "
                    f"(funding ${funding:+.2f})"
                )
        return messages

    async def force_close(
        self, coins: Optional[List[str]] = None
    ) -> List[str]:
        """User-initiated close of positions.

        coins=None  -> flatten every open position
        coins=[...] -> close only positions for those coins (plus any
                       pair siblings — we never leave a pair half-open)

        Returns a list of log messages (same shape as check_trailing_stops)
        so callers can pipe them into state.add_log.

        Does NOT stop the strategy loop — the user must click Stop on the
        Strategy tab if they want to block further entries. This matches
        the locked-in decision: "Positions only".
        """
        with self.state._lock:
            targets = [p for p in self.state.positions if coins is None or p.coin in coins]
            self._backoff.clear()  # the kill switch never waits
        if not targets:
            return [
                "[KILL] No positions to close"
                if coins is None
                else f"[KILL] No matching positions for {coins}"
            ]
        return [
            f"[KILL] Force-closing {', '.join(sorted(p.coin for p in targets))}"
        ] + await self.close_positions(targets, "KILL", "manual")

    # ------------------------------------------------------------------
    # Exchange sync — the exchange is the source of truth
    # ------------------------------------------------------------------

    async def sync_with_exchange(self) -> List[str]:
        """Adopt what happened on the exchange behind our back.

        Raises ExchangeUnavailable, changing nothing, if positions or the fills
        that explain a missing one cannot be read.
        """
        # Taken before the request: a position opened or closed while it runs
        # must not be judged by the older answer.
        with self.state._lock:
            before = [
                (p, p.size) for p in self.state.positions if p.coin not in self.state.closing
            ]
            known = {p.coin for p in self.state.positions}
        # Orders before positions, so a trigger is never older than the
        # position data that makes it look orphaned.
        orders: Optional[List[dict]] = None
        messages: List[str] = []
        try:
            orders = await self.client.get_open_orders()
        except Exception as exc:
            messages.append(f"[SYNC] Could not check the native stops: {exc}")
        exchange = await self.client.get_open_positions()

        untracked = set()
        managed = {}  # what we track of each exchange position, signed
        reduced = []
        for pos, size in before:
            szi = exchange.get(pos.coin, {}).get("szi", 0.0)
            held = max(0.0, szi if pos.side == "long" else -szi)
            if (szi and not held) or held > size + SIZE_EPS:
                untracked.add(pos.coin)  # flipped, or more than we opened
            managed[pos.coin] = min(held, size) * (1 if pos.side == "long" else -1)
            if held < size - SIZE_EPS:
                gone = round(size - held, 8)
                reduced.append((pos, size, gone, await self._fills_since_entry(pos)))
            else:
                self._missing.pop(pos.coin, None)

        half_closed_pairs = set()
        for pos, size, gone, fills in reduced:
            if not self._claim(pos):
                continue
            try:
                if pos.size != size:  # we closed part of it in the meantime
                    continue
                message = self._settle_exchange_close(pos, gone, fills, "SYNC")
                if message and pos.coin not in exchange and not self._is_tracked(pos):
                    message += await self._cancel_leftovers(pos.coin)
            finally:
                self._release(pos)
            if self._missing.get(pos.coin, (0, 0))[0] == 1:
                messages.append(
                    f"[SYNC] {pos.coin} is smaller or missing on the exchange, but no fill "
                    "explains it — keeping it and its stops until that is confirmed"
                )
            if message:
                messages.append(message)
                if pos.pair_id and not self._is_tracked(pos):
                    half_closed_pairs.add(pos.pair_id)

        with self.state._lock:
            tracked = {p.coin for p in self.state.positions}
            untracked |= set(exchange) - known - tracked
            for coin in sorted(untracked - self.state.untracked_coins):
                messages.append(
                    f"[SYNC] {coin} has an exchange position we do not manage — "
                    f"no entries until it is gone"
                )
            self.state.untracked_coins = untracked
            siblings = [p for p in self.state.positions if p.pair_id in half_closed_pairs]
            busy = tracked | self.state.closing
            busy |= {t.coin for t in self.state.trade_history if "fills" in t.unsettled}

        if siblings:
            messages += await self.close_positions(siblings, "SYNC", "pair_sibling")

        if orders is not None:
            messages += await self._restore_stops(
                [p for p, _ in before if managed[p.coin]], orders
            )

        if untracked:
            prices: Dict[str, float] = {}
            try:
                prices = await self.client.get_exchange_prices()
            except Exception as exc:  # the entry price is a good enough stand-in
                logger.warning("Untracked positions valued at entry: %s", exc)
            self.state.untracked_notional = sum(
                abs(exchange[c]["szi"] - managed.get(c, 0.0))
                * (prices.get(c) or exchange[c]["entry_px"])
                for c in untracked
            )
        else:
            self.state.untracked_notional = 0.0

        orphans: Dict[str, List[int]] = {}
        for o in orders or []:
            if not (o.get("isTrigger") and o.get("reduceOnly")):
                continue
            if o["coin"] in exchange.keys() | busy:
                self._missing.pop(o["oid"], None)
            elif self._confirmed_missing(o["oid"]):
                orphans.setdefault(o["coin"], []).append(o["oid"])
            else:
                self._hold_entries(o["coin"])
        for coin, oids in sorted(orphans.items()):
            # By id: a position opened meanwhile must keep its new stop.
            done = await self.client.cancel_all_orders(coin, oids)
            if not done:
                self._hold_entries(coin)
            messages.append(
                f"[SYNC] Leftover TP/SL on flat {coin} "
                f"{'cancelled' if done else 'could NOT be cancelled, will retry'}"
            )
        return messages + await self._settle_costs()

    async def _restore_stops(
        self, positions: List[ActivePosition], orders: List[dict]
    ) -> List[str]:
        """Give every position without a full-size native stop a new one, and
        close it if the exchange refuses."""
        messages, refused = [], []
        for pos in positions:
            if pos.coin in self.state.closing or not self._is_tracked(pos):
                continue
            if self._has_stop(pos, orders):
                continue
            try:
                if await self._stop_is_on_its_way(pos):
                    continue
            except Exception as exc:
                messages.append(f"[SYNC] Could not check the native stop of {pos.coin}: {exc}")
                continue
            messages.append(f"[SYNC] {pos.coin} has no full-size native stop — placing one")
            if await self._place_native_stop(pos) is False:
                refused.append(pos)
        if refused:
            messages += await self.close_positions(refused, "SYNC", "no_native_stop")
        return messages

    @staticmethod
    def _has_stop(pos: ActivePosition, orders: List[dict]) -> bool:
        covered = 0.0
        for o in orders:
            if (
                o.get("coin") == pos.coin and o.get("isTrigger") and o.get("reduceOnly")
                and o.get("orderType") == "Stop Market"
                and o.get("side") == ("A" if pos.side == "long" else "B")
            ):
                if o.get("isPositionTpsl"):  # covers the whole position; its sz is 0
                    return True
                covered += float(o["sz"])
        return covered >= pos.size - SIZE_EPS

    async def _stop_is_on_its_way(self, pos: ActivePosition) -> bool:
        """True if the stop we placed ourselves is live, or so new that the open
        orders may not show it yet."""
        placed = self._native_stops.get(pos.coin)
        if placed is None or placed[0] is not pos:
            return False
        _, oid, placed_at = placed
        order = await self.client.get_order(oid) if oid is not None else None
        if order is None:
            return time.monotonic() - placed_at < FRESH_ORDER_SEC
        return (
            order["status"] == "open"
            and order["size"] - order["filled"] >= pos.size - SIZE_EPS
        )

    # ------------------------------------------------------------------
    # Price updates & trailing-stop adjustment
    # ------------------------------------------------------------------

    async def tighten_stop(
        self,
        pos: ActivePosition,
        new_stop_price: float,
        reason: str = "",
    ) -> Tuple[bool, Optional[str]]:
        """Move a position's stop strictly towards current price.

        Safety invariant: place the new native stop BEFORE cancelling the old
        one. There is never a moment without a stop. If placing the new stop
        fails, the old stop and pos.stop_loss_price remain unchanged.
        """
        if not self._is_tracked(pos) or pos.coin in self.state.closing:
            return False, "position_not_open"

        try:
            prices = await self.client.get_exchange_prices()
            current_price = prices.get(pos.coin) or pos.current_price
        except Exception:
            current_price = pos.current_price

        try:
            formatted = self.client.format_price(float(new_stop_price), pos.coin)
        except Exception as exc:
            return False, f"invalid_stop_price:{exc}"

        with self.state._lock:
            if not self._is_tracked(pos) or pos.coin in self.state.closing:
                return False, "position_not_open"
            cur_stop = pos.stop_loss_price
            size = pos.size

        err = check_tighten_stop(pos.side, cur_stop, formatted, current_price)
        if err:
            return False, err

        try:
            open_orders = await self.client.get_open_orders()
        except Exception as exc:
            return False, f"open_orders_unavailable:{exc}"

        close_side_code = "A" if pos.side == "long" else "B"
        old_sl_oids = [
            int(o["oid"])
            for o in open_orders
            if (
                o.get("coin") == pos.coin
                and o.get("isTrigger")
                and o.get("reduceOnly")
                and o.get("orderType") == "Stop Market"
                and o.get("side") == close_side_code
                and o.get("oid") is not None
            )
        ]

        # Step 1: place the NEW native stop BEFORE cancelling any existing stop.
        placed = await self._place_native(pos, formatted, is_tp=False)
        if placed is not True:
            return False, "native_stop_placement_failed"

        new_oid: Optional[int] = None
        tracked_stop = self._native_stops.get(pos.coin)
        if tracked_stop and tracked_stop[0] is pos:
            new_oid = tracked_stop[1]

        with self.state._lock:
            if not self._is_tracked(pos):
                return False, "position_closed_during_tighten"
            pos.stop_loss_price = formatted

        # Step 2: cancel ONLY the old stop order IDs (never the new one).
        to_cancel = [oid for oid in old_sl_oids if oid != new_oid]
        if to_cancel:
            try:
                await self.client.cancel_all_orders(pos.coin, to_cancel)
            except Exception as exc:
                logger.warning("Old stop cancel failed after tightening %s: %s", pos.coin, exc)
                self.state.add_log(
                    f"[RISK] Tightened stop for {pos.coin} to ${formatted:,.6g} "
                    f"(warning: old stop cancel failed, sync will clean up)"
                )

        if self.recorder is not None:
            self.recorder.record(
                "stop_tightened",
                state=self.state,
                coin=pos.coin,
                strategy=pos.signal.strategy if pos.signal else None,
                direction=pos.side.upper(),
                reason=reason or "tighten_stop",
                prices={pos.coin: current_price} if current_price > 0 else {},
                trade_id=pos.trade_id,
                extra={
                    "old_stop_price": cur_stop,
                    "new_stop_price": formatted,
                    "size": size,
                    "new_oid": new_oid,
                },
            )
        return True, None

    async def reduce_position(
        self,
        pos: ActivePosition,
        percent: float,
        tag: str,
        reason: str,
    ) -> Tuple[bool, Optional[str]]:
        """Partially close *percent* (0 < percent < 100) of *pos*, keeping a stop at all times."""
        if not (0.0 < float(percent) < 100.0):
            return False, "reduce_percent_out_of_range"
        if not self._claim(pos):
            return False, "position_not_open"
        try:
            with self.state._lock:
                orig_size = pos.size
            try:
                reduce_size = self.client.format_size(orig_size * (float(percent) / 100.0), pos.coin)
            except Exception as exc:
                return False, f"invalid_reduce_size:{exc}"
            if reduce_size <= SIZE_EPS or (orig_size - reduce_size) <= SIZE_EPS:
                return False, "reduce_size_invalid"

            try:
                open_orders = await self.client.get_open_orders()
            except Exception:
                open_orders = []
            close_side_code = "A" if pos.side == "long" else "B"
            old_sl_oids = [
                int(o["oid"])
                for o in open_orders
                if (
                    o.get("coin") == pos.coin
                    and o.get("isTrigger")
                    and o.get("reduceOnly")
                    and o.get("orderType") == "Stop Market"
                    and o.get("side") == close_side_code
                    and o.get("oid") is not None
                )
            ]
            old_tp_oids = [
                int(o["oid"])
                for o in open_orders
                if (
                    o.get("coin") == pos.coin
                    and o.get("isTrigger")
                    and o.get("reduceOnly")
                    and o.get("orderType") == "Take Profit Market"
                    and o.get("side") == close_side_code
                    and o.get("oid") is not None
                )
            ]

            reduce_fn = getattr(self.client, "reduce_position", None)
            if not callable(reduce_fn):
                return False, "reduce_not_supported"
            result = await reduce_fn(pos.coin, reduce_size)
            if result.already_flat:
                fills = await self._fills_since_entry(pos)
                self._settle_exchange_close(pos, pos.size, fills, tag)
                if not self._is_tracked(pos):
                    await self._cancel_leftovers(pos.coin)
                return False, "already_flat"
            if not result.success:
                return False, result.error_message or "reduce_failed"

            size = min(result.executed_size, pos.size)
            fee = result.fee * size / result.executed_size
            liq_penalty = getattr(result, "liquidation_penalty", 0.0) * size / result.executed_size
            trade_id = pos.trade_id
            close_side = "sell" if pos.side == "long" else "buy"
            pnl = self._book_close(
                pos, size, result.executed_price, fee, reason,
                order_id=result.order_id, liquidation_penalty=liq_penalty,
            )
            if self.recorder is not None:
                fill_id = result.fill_id or (
                    f"reduce:{result.order_id}:{pos.coin}:{size}:{result.executed_price}:{result.timestamp}"
                    if result.order_id
                    else f"reduce:{trade_id}:{pos.coin}:{size}:{result.executed_price}:{result.timestamp}"
                )
                gross = self._calculate_pnl_values(pos.side, pos.entry_price, result.executed_price, size)
                self.recorder.record(
                    "order",
                    state=self.state,
                    coin=pos.coin,
                    strategy=pos.signal.strategy if pos.signal else None,
                    direction="SHORT" if close_side == "sell" else "LONG",
                    reason=reason,
                    prices={pos.coin: result.executed_price},
                    spread=getattr(result, "spread", None),
                    trade_id=trade_id,
                    extra={
                        "side": close_side,
                        "size": size,
                        "reduce_only": True,
                        "partial_reduce": True,
                        "order_id": result.order_id,
                    },
                )
                self.recorder.record_fill_once(
                    fill_id,
                    coin=pos.coin,
                    side=close_side,
                    size=size,
                    price=result.executed_price,
                    fee=fee,
                    closed_pnl=gross,
                    liquidation_penalty=liq_penalty,
                    is_entry=False,
                    order_id=result.order_id,
                    trade_id=trade_id,
                    strategy=pos.signal.strategy if pos.signal else None,
                    direction=pos.side.upper(),
                    reason=reason,
                    spread=getattr(result, "spread", None),
                    state=self.state,
                    timestamp=result.timestamp,
                )
                self.recorder.record(
                    "exit",
                    state=self.state,
                    coin=pos.coin,
                    strategy=pos.signal.strategy if pos.signal else None,
                    direction=pos.side.upper(),
                    reason=reason,
                    prices={pos.coin: result.executed_price},
                    spread=getattr(result, "spread", None),
                    trade_id=trade_id,
                    extra={
                        "entry_price": pos.entry_price,
                        "exit_price": result.executed_price,
                        "size": size,
                        "pnl": pnl,
                        "fees": fee + pos.entry_price * size * TAKER_FEE_RATE,
                        "order_id": result.order_id,
                        "partial_reduce": True,
                        "plan": pos.plan,
                    },
                )

            if self._is_tracked(pos) and pos.size > SIZE_EPS:
                # Replace stops for the new smaller size: place NEW before cancelling OLD.
                new_sl_ok = await self._place_native_stop(pos)
                if new_sl_ok is True:
                    tracked_stop = self._native_stops.get(pos.coin)
                    new_sl_oid = tracked_stop[1] if (tracked_stop and tracked_stop[0] is pos) else None
                    to_cancel = [oid for oid in old_sl_oids if oid != new_sl_oid]
                    if to_cancel:
                        try:
                            await self.client.cancel_all_orders(pos.coin, to_cancel)
                        except Exception:
                            logger.warning("Old SL cancel failed after reducing %s", pos.coin)
                if pos.take_profit_price > 0:
                    new_tp_ok = await self._place_native(pos, pos.take_profit_price, is_tp=True)
                    if new_tp_ok is True and old_tp_oids:
                        try:
                            await self.client.cancel_all_orders(pos.coin, old_tp_oids)
                        except Exception:
                            logger.warning("Old TP cancel failed after reducing %s", pos.coin)
                self.state.add_log(
                    f"[{tag}] Reduced {pos.coin} {pos.side.upper()} by {size:g} "
                    f"@ ${result.executed_price:,.6g} (remaining={pos.size:g}, PnL=${pnl:+.2f})"
                )
            else:
                await self._cancel_leftovers(pos.coin)
                self.state.add_log(
                    f"[{tag}] Reduced {pos.coin} {pos.side.upper()} to flat "
                    f"@ ${result.executed_price:,.6g} (PnL=${pnl:+.2f})"
                )
            return True, None
        except Exception as exc:
            logger.exception("Failed to reduce position %s", pos.coin)
            return False, str(exc)
        finally:
            self._release(pos)

    def update_position_prices(self, prices: Dict[str, float]):
        with self.state._lock:
            for pos in self.state.positions:
                new_price = prices.get(pos.coin)
                if not (new_price and new_price > 0):  # also skips NaN
                    continue

                pos.current_price = new_price

                # AI trader uses exact fixed stops (tightened only explicitly),
                # never an automatic trailing stop.
                if pos.signal and pos.signal.strategy == AI_STRATEGY_KEY:
                    pos.trailing_stop_price = 0.0
                    pos.unrealized_pnl = self._calculate_pnl(pos, new_price)
                    continue

                trail_pct = config.TRAILING_STOP_PCT
                if pos.signal and pos.signal.trailing_stop_pct:
                    trail_pct = pos.signal.trailing_stop_pct

                is_long = pos.side == "long"

                if is_long:
                    if new_price > pos.high_water_mark:
                        pos.high_water_mark = new_price
                        pos.trailing_stop_price = new_price * (1 - trail_pct)
                else:
                    if new_price < pos.high_water_mark:
                        pos.high_water_mark = new_price
                        pos.trailing_stop_price = new_price * (1 + trail_pct)

                # Unrealised PnL
                pos.unrealized_pnl = self._calculate_pnl(pos, new_price)

    # ------------------------------------------------------------------
    # Daily limits
    # ------------------------------------------------------------------

    def roll_daily(self, now: Optional[float] = None) -> None:
        """Start a new daily_pnl when the UTC date changes."""
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        with self.state._lock:
            if self.state.daily_date and self.state.daily_date != today:
                self.state.daily_pnl = 0.0
            self.state.daily_date = today

    def is_equity_fresh(self) -> bool:
        """True if account equity is known (> 0) and fresh."""
        if self.state.account_value <= 0:
            return False
        if (
            self.state.equity_updated > 0
            and time.monotonic() - self.state.equity_updated > config.MAX_EQUITY_AGE
        ):
            return False
        return True

    def _equity_known(self) -> bool:
        if self.state.account_value <= 0:
            self.state.add_log("[RISK] Account equity unknown or zero — entry blocked")
            return False
        if (
            self.state.equity_updated > 0
            and time.monotonic() - self.state.equity_updated > config.MAX_EQUITY_AGE
        ):
            self.state.add_log("[RISK] Account equity is stale — entry blocked")
            return False
        return True

    def update_peak_drawdown(self) -> Tuple[Optional[str], bool]:
        """Update peak equity and evaluate 15% reduce-only / 30% stop limits.

        Returns (transition_event, should_close_all).
        - Unknown or stale equity never updates the peak and never triggers a stop.
        - 30% stop persists across restarts until cleared by `hyperagent resume`.
        """
        eps = 1e-12
        with self.state._lock:
            if self.state.drawdown_stopped:
                self.state.drawdown_mode = "stopped"
                return None, bool(self.state.positions)
            if not self.is_equity_fresh():
                return None, False

            equity = self.state.account_value
            if equity > self.state.peak_equity:
                self.state.peak_equity = equity

            peak = self.state.peak_equity
            drawdown = (peak - equity) / peak if peak > 0 else 0.0
            prev = self.state.drawdown_mode

            if drawdown >= config.STOP_DRAWDOWN_PCT - eps:
                self.state.drawdown_stopped = True
                self.state.drawdown_stopped_at = time.time()
                self.state.drawdown_mode = "stopped"
                self.state.add_log(
                    f"[RISK] STOP DRAWDOWN ({drawdown:.1%} >= {config.STOP_DRAWDOWN_PCT:.0%}, "
                    f"equity=${equity:,.2f}, peak=${peak:,.2f}) — closing all positions; "
                    "run `hyperagent resume` to re-enable entries"
                )
                return ("drawdown_stop" if prev != "stopped" else None), True

            if drawdown >= config.REDUCE_ONLY_DRAWDOWN_PCT - eps:
                self.state.drawdown_mode = "reduce_only"
                if prev != "reduce_only":
                    self.state.add_log(
                        f"[RISK] REDUCE-ONLY DRAWDOWN ({drawdown:.1%} >= "
                        f"{config.REDUCE_ONLY_DRAWDOWN_PCT:.0%}, equity=${equity:,.2f}, "
                        f"peak=${peak:,.2f}) — no new entries"
                    )
                    return "drawdown_reduce_only", False
                return None, False

            self.state.drawdown_mode = "normal"
            if prev == "reduce_only":
                self.state.add_log(
                    f"[RISK] Drawdown recovered ({drawdown:.1%} < "
                    f"{config.REDUCE_ONLY_DRAWDOWN_PCT:.0%}, equity=${equity:,.2f}, "
                    f"peak=${peak:,.2f}) — entries allowed again"
                )
                return "drawdown_normal", False
            return None, False

    def check_drawdown_limits(self) -> Optional[str]:
        """Return refusal reason if peak drawdown blocks entries, else None."""
        eps = 1e-12
        with self.state._lock:
            if self.state.drawdown_stopped:
                return "drawdown_stop"
            if not self._equity_known():
                return "equity_unknown"
            peak = self.state.peak_equity
            equity = self.state.account_value
            if peak > 0:
                drawdown = (peak - equity) / peak
                if drawdown >= config.STOP_DRAWDOWN_PCT - eps:
                    return "drawdown_stop"
                if drawdown >= config.REDUCE_ONLY_DRAWDOWN_PCT - eps:
                    return "drawdown_reduce_only"
        return None

    async def stop_close_all(self) -> List[str]:
        """Close every open position due to 30% drawdown stop.

        Never waits for entries; clears backoff so the stop fires immediately.
        Positions already in flight are skipped without double-closing, and
        failed closes stay tracked and are retried by check_trailing_stops().
        """
        with self.state._lock:
            targets = list(self.state.positions)
            self._backoff.clear()
        if not targets:
            return []
        return await self.close_positions(targets, "RISK", "drawdown_stop")

    def check_daily_limits(self) -> bool:
        """
        Returns True if we can still open new trades today.
        False when the daily loss cap has been breached or max
        concurrent positions are filled.

        Loss limit is the STRICTER of:
          - absolute USD cap (config.MAX_DAILY_LOSS_USD)
          - percent-of-equity cap (config.MAX_DAILY_LOSS_PCT)

        Open losses count: nobody is watching, so the cap has to stop new
        entries before those losses are realised. Open profits do not offset
        realised losses, because they can still vanish.
        """
        if not self._equity_known():
            return False
        self.roll_daily()
        with self.state._lock:
            unrealized = sum(p.unrealized_pnl for p in self.state.positions)
            loss = self.state.daily_pnl + min(0.0, unrealized)
        abs_limit = -config.MAX_DAILY_LOSS_USD
        pct_limit = -(self.state.account_value * config.MAX_DAILY_LOSS_PCT)
        # Stricter = smaller loss tolerated = LESS negative = max()
        effective_limit = max(abs_limit, pct_limit)
        if loss <= effective_limit:
            self.state.add_log(
                f"[RISK] Daily loss limit: ${loss:.2f} incl. open losses <= ${effective_limit:.2f} "
                f"(abs=${abs_limit:.0f}, {config.MAX_DAILY_LOSS_PCT*100:.0f}%=${pct_limit:.0f})"
            )
            return False

        if len(self.state.positions) >= config.MAX_CONCURRENT_POSITIONS:
            self.state.add_log(
                f"[RISK] Max concurrent positions reached: "
                f"{len(self.state.positions)}/{config.MAX_CONCURRENT_POSITIONS}"
            )
            return False

        return True

    def check_total_exposure(self, new_size_usd: float) -> bool:
        """Block if adding new_size_usd would push total notional above cap."""
        if not self._equity_known():
            return False
        with self.state._lock:
            total_notional = sum(
                pos.size * pos.current_price for pos in self.state.positions
            ) + self.state.untracked_notional
        cap = self.state.account_value * config.MAX_TOTAL_EXPOSURE_MULT
        if total_notional + new_size_usd > cap:
            self.state.add_log(
                f"[RISK] Total exposure cap: ${total_notional:.0f} + ${new_size_usd:.0f} "
                f"> ${cap:.0f} ({config.MAX_TOTAL_EXPOSURE_MULT}x account)"
            )
            return False
        return True

    def check_net_directional(self, direction: str) -> bool:
        """Block if adding this direction would push net bias past the cap."""
        with self.state._lock:
            long_count = sum(1 for p in self.state.positions if p.side == "long")
            short_count = sum(1 for p in self.state.positions if p.side == "short")
        net = long_count - short_count
        if direction == "LONG" and net >= config.MAX_NET_DIRECTIONAL_POSITIONS:
            self.state.add_log(
                f"[RISK] Net directional cap: {net} longs - shorts already at max (+{config.MAX_NET_DIRECTIONAL_POSITIONS})"
            )
            return False
        if direction == "SHORT" and net <= -config.MAX_NET_DIRECTIONAL_POSITIONS:
            self.state.add_log(
                f"[RISK] Net directional cap: {net} longs - shorts already at min (-{config.MAX_NET_DIRECTIONAL_POSITIONS})"
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Position sizing
    # ------------------------------------------------------------------

    def calculate_position_size(
        self, coin: str, price: float, signal: Optional[Signal] = None
    ) -> float:
        if price <= 0:
            return 0.0

        base = config.POSITION_SIZE_USD
        if signal and signal.position_size_usd:
            base = signal.position_size_usd

        atr_val = self.state.atr.get(coin, 0)
        if atr_val > 0 and price > 0:
            atr_pct = atr_val / price
            vol_scalar = 0.02 / max(atr_pct, 0.005)
        else:
            vol_scalar = 1.0

        conv_scalar = 1.0
        if signal and signal.score:
            conv_scalar = signal.score / 75.0

        final_usd = base * vol_scalar * conv_scalar

        # Skip-trade floor: if size falls below the minimum, return 0 to
        # signal the caller to drop the trade rather than forcing a
        # floor-sized position.
        if final_usd < config.MIN_POSITION_SIZE_USD:
            return 0.0

        final_usd = min(config.MAX_POSITION_SIZE_USD, final_usd)

        try:
            sz = self.client.format_size(final_usd / price, coin)
        except ValueError as exc:
            self.state.add_log(f"[RISK] {exc}")
            return 0.0

        # Never round up to reach it: with a coarse lot that can exceed the
        # size and exposure limits.
        if sz * price < MIN_ORDER_USD:
            return 0.0
        return sz

    def check_correlation_guard(self, coin: str, direction: str) -> bool:
        for group in config.CORRELATED_GROUPS:
            group_set = set(group)
            if coin not in group_set:
                continue
            with self.state._lock:
                same_dir_count = sum(
                    1
                    for p in self.state.positions
                    if p.coin in group_set and p.side == direction.lower()
                )
            if same_dir_count >= 2:
                self.state.add_log(
                    f"[RISK] Correlation guard: blocked {direction} {coin} "
                    f"({same_dir_count} correlated positions already open)"
                )
                return False
        return True

    def is_cooled_down(self, coin: str, cooldown: int = 0) -> bool:
        # A close holds its claim until the old stops are cancelled. Entering
        # before that would lose the new position's stop as well.
        # The same goes for stops kept because a close is not proven.
        if coin in self.state.closing or self._unproven(coin):
            return False
        cd = cooldown or config.TRADE_COOLDOWN_DEFAULT
        last = self.state.last_trade_time.get(coin, 0)
        return (time.time() - last) >= cd

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _calculate_pnl_values(side: str, entry_price: float, exit_price: float, size: float) -> float:
        if side == "long":
            return (exit_price - entry_price) * size
        return (entry_price - exit_price) * size

    @staticmethod
    def _calculate_pnl(pos: ActivePosition, exit_price: float) -> float:
        """Compute PnL in USD for a given exit price."""
        if pos.side == "long":
            return (exit_price - pos.entry_price) * pos.size
        else:  # short
            return (pos.entry_price - exit_price) * pos.size
