"""AI trader engine (part 1): snapshot, Claude API call, spending, universe, plans & lessons.

Paper mode only. No setting may override this.
Claude decides; code enforces every guardrail independently.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import logging
import math
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

import anthropic
from anthropic import Anthropic

from hyperagent import config
from hyperagent.core.ai_limits import (
    AI_STRATEGY_KEY,
    ALLOWED_COIN_COUNT,
    ALLOWED_MODE,
    CLAUDE_BASE_URL,
    CLAUDE_EFFORT,
    CLAUDE_MAX_RETRIES,
    CLAUDE_MAX_TOKENS,
    CLAUDE_MODEL,
    CLAUDE_TIMEOUT_SEC,
    COIN_REFRESH_DAYS,
    DAILY_BUDGET_USD,
    DEFAULT_SCHEDULE_MINUTE,
    MAX_CLOSED_TRADES_IN_INPUT,
    MAX_COIN_LEVERAGE,
    MAX_CONSECUTIVE_FAILURES,
    MAX_DAY_LOSS_PCT,
    MAX_HOLD_HOURS,
    MAX_INPUT_TOKENS_EST,
    MAX_LESSONS_IN_INPUT,
    MAX_NEW_TRADES_PER_DAY,
    MAX_OPEN_POSITIONS,
    MAX_REFUSALS_IN_INPUT,
    MAX_RISK_PER_TRADE_PCT,
    MAX_TOTAL_LEVERAGE,
    MONTHLY_BUDGET_USD,
    ActionDecision,
    CloseAction,
    EvalContext,
    OpenAction,
    ParsedAction,
    ParsedAnswer,
    PositionView,
    ReduceAction,
    TightenStopAction,
    build_response_schema,
    build_system_prompt,
    calculate_usage_cost,
    can_run_extra_event_call,
    check_budget,
    check_day_loss_limit,
    check_input_freshness,
    check_open_action,
    check_tighten_stop,
    compute_candle_metrics,
    compute_prompt_version,
    estimate_input_tokens,
    estimate_worst_case_cost,
    evaluate_actions,
    format_user_message,
    is_hourly_call_due,
    next_scheduled_call_time,
    parse_and_validate_answer,
    utc_day_key,
    utc_iso,
    utc_month_key,
    validate_api_key,
    validate_paper_mode,
)
from hyperagent.core.state import ActivePosition, AgentState, TradeRecord
from hyperagent.core.store import (
    ai_spending_path,
    ai_state_path,
    ai_universe_path,
    atomic_write,
)

logger = logging.getLogger(__name__)

# Top N coins by 24h volume checked for 7-day daily candle volume when refreshing top 15.
_UNIVERSE_CANDIDATE_POOL = 35
_SNAPSHOT_CONCURRENCY = 5
_UNIVERSE_CONCURRENCY = 4
_HL_WEIGHT_SOFT_LIMIT_PER_MIN = 850.0
_MAX_STORED_REFUSALS = 50
_MAX_STORED_LESSONS = 100
_MAX_STORED_SEEN_TRADES = 500


# ---------------------------------------------------------------------------
# Anthropic SDK client construction (strict key & base_url isolation)
# ---------------------------------------------------------------------------


def get_configured_api_key() -> str:
    """Read the API key ONLY from HYPERAGENT_ANTHROPIC_API_KEY (never ANTHROPIC_API_KEY)."""
    env_val = os.environ.get("HYPERAGENT_ANTHROPIC_API_KEY")
    if env_val is not None:
        return env_val.strip()
    return (getattr(config, "HYPERAGENT_ANTHROPIC_API_KEY", "") or "").strip()


def build_anthropic_client(api_key: Optional[str] = None) -> Anthropic:
    """Construct the official Anthropic SDK client with an explicit key and fixed URL.

    Never builds a client without an explicit valid key: the SDK would otherwise
    search environment variables, profiles or local credential files.
    """
    raw_key = get_configured_api_key() if api_key is None else api_key
    validated = validate_api_key(raw_key)
    return Anthropic(
        api_key=validated,
        base_url=CLAUDE_BASE_URL,
        timeout=CLAUDE_TIMEOUT_SEC,
        max_retries=CLAUDE_MAX_RETRIES,
    )


# ---------------------------------------------------------------------------
# Crash-safe spending ledger ($3/UTC day, $90/UTC month)
# ---------------------------------------------------------------------------


class SpendingLedger:
    """Persisted API spending ledger with pre-call worst-case reservations.

    - Reserves worst-case cost on disk BEFORE each API call.
    - After a crash mid-call, the reservation stays booked on disk.
    - If the spending file exists and is unreadable/corrupt, refuses ALL calls
      and never overwrites the file.
    """

    def __init__(self, path: Optional[Path] = None, state_file: Optional[Path] = None):
        self.path = Path(path) if path is not None else ai_spending_path(state_file)
        self._lock = threading.Lock()
        self.unreadable: bool = False
        self._error_logged: bool = False

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Cross-process exclusive lock so concurrent processes (e.g. TUI + ai-check)
        never lose each other's reservations or spending updates."""
        lock_path = Path(os.path.realpath(self.path)).with_name(f"{self.path.name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()

    def _load_unlocked(self) -> Optional[dict]:
        if not self.path.is_file():
            self.unreadable = False
            self._error_logged = False
            return {"version": 1, "daily": {}, "monthly": {}, "reservations": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("spending file top level is not an object")
            daily = raw.get("daily")
            monthly = raw.get("monthly")
            reservations = raw.get("reservations", {})
            if not isinstance(daily, dict) or not isinstance(monthly, dict) or not isinstance(reservations, dict):
                raise ValueError("spending file missing daily/monthly/reservations dicts")
            for bucket in (daily, monthly):
                for k, v in bucket.items():
                    if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, (int, float)):
                        raise ValueError(f"invalid spending value for {k!r}")
                    if not math.isfinite(float(v)) or float(v) < 0:
                        raise ValueError(f"negative or non-finite spending for {k!r}")
            self.unreadable = False
            self._error_logged = False
            return {
                "version": int(raw.get("version", 1)),
                "daily": {str(k): float(v) for k, v in daily.items()},
                "monthly": {str(k): float(v) for k, v in monthly.items()},
                "reservations": dict(reservations),
            }
        except Exception as exc:
            self.unreadable = True
            if not self._error_logged:
                self._error_logged = True
                logger.error("AI spending file %s is unreadable, blocking calls: %s", self.path, exc)
            return None

    def _save_unlocked(self, data: dict) -> bool:
        try:
            atomic_write(self.path, json.dumps(data, sort_keys=True, separators=(",", ":")))
            return True
        except OSError as exc:
            logger.error("Could not write AI spending file %s: %s", self.path, exc)
            return False

    def totals(self, now: float) -> Tuple[float, float, bool]:
        """Return (day_spent_usd, month_spent_usd, unreadable)."""
        with self._lock:
            try:
                with self._file_lock():
                    data = self._load_unlocked()
            except OSError as exc:
                self.unreadable = True
                logger.error("Could not lock AI spending file %s: %s", self.path, exc)
                return 0.0, 0.0, True
            if data is None:
                return 0.0, 0.0, True
            day = utc_day_key(now)
            month = utc_month_key(now)
            return float(data["daily"].get(day, 0.0)), float(data["monthly"].get(month, 0.0)), False

    def reserve(self, worst_case_usd: float, now: float) -> Tuple[Optional[str], Optional[str]]:
        """Atomically reserve worst_case_usd before an API call.

        Returns (reservation_id, None) on success, else (None, reason).
        """
        if isinstance(worst_case_usd, bool) or not isinstance(worst_case_usd, (int, float)) or not math.isfinite(worst_case_usd) or worst_case_usd < 0:
            return None, "invalid_reservation_amount"
        with self._lock:
            try:
                with self._file_lock():
                    data = self._load_unlocked()
                    if data is None:
                        return None, "spending_file_unreadable"
                    day = utc_day_key(now)
                    month = utc_month_key(now)
                    day_spent = float(data["daily"].get(day, 0.0))
                    month_spent = float(data["monthly"].get(month, 0.0))
                    ok, reason = check_budget(day_spent, month_spent, float(worst_case_usd))
                    if not ok:
                        return None, reason

                    res_id = f"res_{int(now * 1000)}_{secrets.token_hex(6)}"
                    data["daily"][day] = round(day_spent + float(worst_case_usd), 8)
                    data["monthly"][month] = round(month_spent + float(worst_case_usd), 8)
                    data["reservations"][res_id] = {
                        "day": day,
                        "month": month,
                        "reserved_usd": float(worst_case_usd),
                        "actual_usd": None,
                        "status": "reserved",
                        "created_at": float(now),
                    }
                    if not self._save_unlocked(data):
                        return None, "spending_write_failed"
                    return res_id, None
            except OSError as exc:
                logger.error("Could not lock AI spending file %s: %s", self.path, exc)
                return None, "spending_file_unreadable"

    def settle(
        self,
        res_id: str,
        actual_usd: float,
        tokens: Optional[Dict[str, int]] = None,
    ) -> bool:
        """Replace a reservation with the real billed cost."""
        if isinstance(actual_usd, bool) or not isinstance(actual_usd, (int, float)) or not math.isfinite(actual_usd) or actual_usd < 0:
            return False
        with self._lock:
            try:
                with self._file_lock():
                    data = self._load_unlocked()
                    if data is None:
                        return False
                    res = data["reservations"].get(res_id)
                    if not isinstance(res, dict):
                        return False
                    if res.get("status") == "settled":
                        return True
                    day = str(res["day"])
                    month = str(res["month"])
                    reserved = float(res["reserved_usd"])
                    delta = float(actual_usd) - reserved
                    data["daily"][day] = max(0.0, round(float(data["daily"].get(day, 0.0)) + delta, 8))
                    data["monthly"][month] = max(0.0, round(float(data["monthly"].get(month, 0.0)) + delta, 8))
                    res["actual_usd"] = float(actual_usd)
                    res["status"] = "settled"
                    if tokens is not None:
                        res["tokens"] = dict(tokens)
                    return self._save_unlocked(data)
            except OSError as exc:
                logger.error("Could not lock AI spending file %s: %s", self.path, exc)
                return False

    def release_unbilled(self, res_id: str) -> bool:
        """Release a reservation to $0 only when the server definitely billed 0 tokens."""
        return self.settle(res_id, 0.0)


# ---------------------------------------------------------------------------
# Weekly top-15 Hyperliquid perp universe
# ---------------------------------------------------------------------------


class UniverseManager:
    """Maintains the top-15 Hyperliquid perps by 7-day traded value, refreshed weekly.

    A download error on any candidate aborts the refresh and keeps the previous
    list so a transient failure can never drop a major coin like BTC.
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        state_file: Optional[Path] = None,
        read_only: bool = False,
    ):
        self.path = Path(path) if path is not None else ai_universe_path(state_file)
        self.read_only = bool(read_only)
        self._lock = threading.Lock()
        self.coins: List[str] = []
        self.refreshed_at: float = 0.0
        self.volumes_7d: Dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            coins = [str(c) for c in (raw.get("coins") or []) if isinstance(c, str) and c]
            refreshed_at = float(raw.get("refreshed_at", 0.0))
            vols = {
                str(k): float(v)
                for k, v in (raw.get("volumes_7d") or {}).items()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            }
            if coins:
                self.coins = coins[:ALLOWED_COIN_COUNT]
                self.refreshed_at = refreshed_at
                self.volumes_7d = vols
        except Exception as exc:
            logger.warning("Could not load AI universe file %s: %s", self.path, exc)

    def _save_unlocked(self) -> None:
        if self.read_only:
            return
        payload = {
            "version": 1,
            "coins": list(self.coins),
            "refreshed_at": float(self.refreshed_at),
            "volumes_7d": dict(self.volumes_7d),
        }
        atomic_write(self.path, json.dumps(payload, sort_keys=True, separators=(",", ":")))

    def needs_refresh(self, now: float) -> bool:
        with self._lock:
            if not self.coins or self.refreshed_at <= 0:
                return True
            return (now - self.refreshed_at) >= COIN_REFRESH_DAYS * 86400.0

    def get_coins(self) -> List[str]:
        with self._lock:
            return list(self.coins)

    async def refresh_if_needed(
        self,
        client: Any,
        candle_cache: Any,
        now: float,
        force: bool = False,
    ) -> List[str]:
        if not force and not self.needs_refresh(now):
            return self.get_coins()

        try:
            meta = await client.get_meta_and_asset_ctxs()
            if not meta or not isinstance(meta, (list, tuple)) or len(meta) < 2:
                raise RuntimeError("metaAndAssetCtxs unavailable")
            universe = meta[0].get("universe") or []
            ctxs = meta[1] or []
            candidates: List[Tuple[str, float]] = []
            for asset, ctx in zip(universe, ctxs):
                if asset.get("isDelisted"):
                    continue
                name = str(asset.get("name") or "")
                if not name:
                    continue
                try:
                    day_vol = float(ctx.get("dayNtlVlm") or 0.0)
                except (TypeError, ValueError):
                    day_vol = 0.0
                if not math.isfinite(day_vol):
                    day_vol = 0.0
                candidates.append((name, day_vol))

            if not candidates:
                raise RuntimeError("no tradeable perps in universe")
            if candle_cache is None:
                raise RuntimeError("candle_cache unavailable for 7d universe ranking")

            # Sort by 24h notional volume to bound candle calls to the top pool.
            candidates.sort(key=lambda item: (-item[1], item[0]))
            pool = candidates[:_UNIVERSE_CANDIDATE_POOL]

            sem = asyncio.Semaphore(_UNIVERSE_CONCURRENCY)

            async def _fetch_7d_vol(coin: str) -> Tuple[str, Optional[float]]:
                async with sem:
                    await _pace_weight(client)
                    try:
                        candles = await candle_cache.get(coin, "1d", 7)
                    except Exception:
                        return coin, None
                    # Empty list means download failed or latest closed bar missing.
                    # A coin genuinely newer than 7 days returns 1..6 valid closed bars.
                    if not candles:
                        return coin, None
                    vol_sum = 0.0
                    for c in candles[-7:]:
                        try:
                            v = float(c.get("v", 0.0))
                            px = float(c.get("c", 0.0))
                            if math.isfinite(v) and math.isfinite(px) and v >= 0 and px > 0:
                                vol_sum += v * px
                        except (TypeError, ValueError):
                            continue
                    return coin, vol_sum

            results = await asyncio.gather(*(_fetch_7d_vol(coin) for coin, _ in pool))
            missing = [coin for coin, vol in results if vol is None]
            if missing:
                raise RuntimeError(
                    f"incomplete 7d candle data for {len(missing)} candidate(s) "
                    f"(e.g. {', '.join(missing[:5])}); keeping previous coin list"
                )

            volumes_7d: Dict[str, float] = {coin: float(vol) for coin, vol in results if vol is not None}
            ranked = sorted(
                volumes_7d.items(),
                key=lambda item: (-item[1], item[0]),
            )
            top_coins = [c for c, v in ranked if v > 0][:ALLOWED_COIN_COUNT]
            if not top_coins:
                raise RuntimeError("could not rank any coins by 7d traded value")

            with self._lock:
                self.coins = top_coins
                self.refreshed_at = float(now)
                self.volumes_7d = {c: round(volumes_7d[c], 2) for c in top_coins}
                self._save_unlocked()
            return list(top_coins)
        except Exception as exc:
            logger.warning("AI universe refresh failed: %s", exc)
            return self.get_coins()


async def _pace_weight(client: Any) -> None:
    """Soft-pace requests when recent IP weight approaches Hyperliquid's 1,200/min cap."""
    fn = getattr(client, "recent_weight_per_min", None)
    if not callable(fn):
        return
    try:
        while fn() > _HL_WEIGHT_SOFT_LIMIT_PER_MIN:
            await asyncio.sleep(0.5)
    except Exception:
        return


# ---------------------------------------------------------------------------
# Persistent AI state (day-start equity, trades/day, failures, lessons, etc.)
# ---------------------------------------------------------------------------


@dataclass
class AIStateData:
    day_date: str = ""
    day_start_equity: float = 0.0
    opened_trades_by_day: Dict[str, List[str]] = field(default_factory=dict)
    consecutive_failures: int = 0
    last_call_hour_key: str = ""
    last_call_time: float = 0.0
    last_decision_summary: str = ""
    last_decision_time: float = 0.0
    last_prompt_version: str = ""
    extra_calls_by_day: Dict[str, int] = field(default_factory=dict)
    last_extra_call_time: float = 0.0
    refused_actions: List[Dict[str, Any]] = field(default_factory=list)
    lessons: List[Dict[str, Any]] = field(default_factory=list)
    seen_closed_trade_ids: List[str] = field(default_factory=list)


class AIStateStore:
    """Thread-safe persistence for AI trader's operational state.

    Fail-closed on corruption or save failure: a damaged file is NEVER
    overwritten and blocks all new opens (while closes and stops keep working).
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        state_file: Optional[Path] = None,
        read_only: bool = False,
    ):
        self.path = Path(path) if path is not None else ai_state_path(state_file)
        self.read_only = bool(read_only)
        self._lock = threading.Lock()
        self.data = AIStateData()
        self.unreadable: bool = False
        self.unreadable_reason: str = ""
        self.save_failed: bool = False
        self._error_logged: bool = False
        self.load()

    def health_error(self) -> Optional[str]:
        if self.unreadable:
            return self.unreadable_reason or "ai_state_unreadable"
        if self.save_failed:
            return "ai_state_not_saved"
        return None

    def mark_missing_after_prior_activity(self) -> None:
        with self._lock:
            self.unreadable = True
            self.unreadable_reason = "ai_state_missing_after_prior_activity"
            if not self._error_logged:
                self._error_logged = True
                logger.error(
                    "AI state file %s is missing despite prior AI activity; blocking opens",
                    self.path,
                )

    def load(self) -> bool:
        if not self.path.is_file():
            return False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("ai-state top level is not an object")
            day_start_raw = raw.get("day_start_equity", 0.0)
            fails_raw = raw.get("consecutive_failures", 0)
            if isinstance(day_start_raw, bool) or not isinstance(day_start_raw, (int, float)):
                raise ValueError("invalid day_start_equity")
            day_start = float(day_start_raw)
            if not math.isfinite(day_start) or day_start < 0:
                raise ValueError("negative or non-finite day_start_equity")
            if isinstance(fails_raw, bool) or not isinstance(fails_raw, int) or fails_raw < 0:
                raise ValueError("invalid consecutive_failures")
            opened_raw = raw.get("opened_trades_by_day", {})
            if not isinstance(opened_raw, dict):
                raise ValueError("invalid opened_trades_by_day")
            d = AIStateData(
                day_date=str(raw.get("day_date") or ""),
                day_start_equity=day_start,
                opened_trades_by_day={
                    str(k): [str(x) for x in v]
                    for k, v in opened_raw.items()
                    if isinstance(v, list)
                },
                consecutive_failures=fails_raw,
                last_call_hour_key=str(raw.get("last_call_hour_key") or ""),
                last_call_time=float(raw.get("last_call_time") or 0.0),
                last_decision_summary=str(raw.get("last_decision_summary") or ""),
                last_decision_time=float(raw.get("last_decision_time") or 0.0),
                last_prompt_version=str(raw.get("last_prompt_version") or ""),
                extra_calls_by_day={
                    str(k): max(0, int(v))
                    for k, v in (raw.get("extra_calls_by_day") or {}).items()
                },
                last_extra_call_time=float(raw.get("last_extra_call_time") or 0.0),
                refused_actions=list(raw.get("refused_actions") or [])[-_MAX_STORED_REFUSALS:],
                lessons=list(raw.get("lessons") or [])[-_MAX_STORED_LESSONS:],
                seen_closed_trade_ids=[
                    str(x) for x in (raw.get("seen_closed_trade_ids") or [])
                ][-_MAX_STORED_SEEN_TRADES:],
            )
            with self._lock:
                self.data = d
                self.unreadable = False
                self.unreadable_reason = ""
                self._error_logged = False
            return True
        except Exception as exc:
            with self._lock:
                self.unreadable = True
                self.unreadable_reason = "ai_state_unreadable"
                if not self._error_logged:
                    self._error_logged = True
                    logger.error(
                        "AI state file %s is unreadable, keeping file and blocking opens: %s",
                        self.path, exc,
                    )
            return False

    def save(self) -> bool:
        if self.read_only:
            return True
        with self._lock:
            if self.unreadable:
                return False
            payload = asdict(self.data)
            try:
                text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                for secret_val in (
                    getattr(config, "HL_AGENT_PRIVATE_KEY", ""),
                    getattr(config, "HYPERAGENT_ANTHROPIC_API_KEY", ""),
                    os.environ.get("HYPERAGENT_ANTHROPIC_API_KEY", ""),
                ):
                    if secret_val and len(secret_val) >= 8 and secret_val in text:
                        text = text.replace(secret_val, "[REDACTED]")
                atomic_write(self.path, text)
                self.save_failed = False
                return True
            except OSError as exc:
                self.save_failed = True
                logger.error("Could not save AI state file %s: %s", self.path, exc)
                return False

    def roll_day(self, now: float, equity: float, equity_fresh: bool) -> bool:
        """Roll UTC day baseline equity at 00:00 UTC (never reset mid-day or on damaged state)."""
        with self._lock:
            if self.unreadable:
                return False
            today = utc_day_key(now)
            changed = False
            if self.data.day_date != today:
                self.data.day_date = today
                self.data.day_start_equity = float(equity) if (equity_fresh and equity > 0) else 0.0
                changed = True
            elif self.data.day_start_equity <= 0 and equity_fresh and equity > 0:
                self.data.day_start_equity = float(equity)
                changed = True
        if changed:
            self.save()
        return changed

    def record_opened_trade(self, now: float, trade_id: str) -> None:
        today = utc_day_key(now)
        with self._lock:
            bucket = self.data.opened_trades_by_day.setdefault(today, [])
            if trade_id not in bucket:
                bucket.append(trade_id)
            # Keep last 14 days of history.
            for k in sorted(self.data.opened_trades_by_day)[:-14]:
                self.data.opened_trades_by_day.pop(k, None)
        self.save()

    def opened_today_count(self, now: float, state: AgentState) -> int:
        """Count AI trades opened today from BOTH ai-state.json and saved bot state."""
        today = utc_day_key(now)
        ids: Set[str] = set()
        with self._lock:
            ids.update(self.data.opened_trades_by_day.get(today, []))
        with state._lock:
            for pos in state.positions:
                if pos.signal and pos.signal.strategy == AI_STRATEGY_KEY:
                    if pos.entry_time > 0 and utc_day_key(pos.entry_time) == today:
                        ids.add(pos.trade_id or f"pos:{pos.coin}:{pos.entry_time}")
            for tr in state.trade_history:
                if tr.strategy == AI_STRATEGY_KEY:
                    if tr.entry_time > 0 and utc_day_key(tr.entry_time) == today:
                        ids.add(tr.trade_id or f"tr:{tr.coin}:{tr.entry_time}")
        return len(ids)

    def add_refusal(self, now: float, action_type: str, coin: str, reason: str, summary: str = "") -> None:
        with self._lock:
            self.data.refused_actions.append(
                {
                    "time": utc_iso(now),
                    "type": action_type,
                    "coin": coin,
                    "reason": reason,
                    "summary": summary[:160],
                }
            )
            self.data.refused_actions = self.data.refused_actions[-_MAX_STORED_REFUSALS:]
        self.save()

    def add_lessons(self, now: float, lessons: Sequence[str], closed_trade_ids: Sequence[str]) -> None:
        if not lessons:
            return
        with self._lock:
            for text in lessons:
                self.data.lessons.append(
                    {
                        "time": utc_iso(now),
                        "text": text,
                        "trade_ids": list(closed_trade_ids),
                    }
                )
            self.data.lessons = self.data.lessons[-_MAX_STORED_LESSONS:]
        self.save()

    def mark_closed_trades_seen(self, trade_ids: Sequence[str]) -> None:
        if not trade_ids:
            return
        with self._lock:
            seen = set(self.data.seen_closed_trade_ids)
            for tid in trade_ids:
                if tid and tid not in seen:
                    self.data.seen_closed_trade_ids.append(tid)
                    seen.add(tid)
            self.data.seen_closed_trade_ids = self.data.seen_closed_trade_ids[-_MAX_STORED_SEEN_TRADES:]
        self.save()


# ---------------------------------------------------------------------------
# Action execution callbacks (wired by app.py or tests)
# ---------------------------------------------------------------------------


@dataclass
class ExecutionCallbacks:
    execute_open: Callable[[OpenAction, float, float, Dict[str, float], str], Tuple[bool, Optional[str], str]]
    execute_close: Callable[[CloseAction], Tuple[bool, Optional[str]]]
    execute_reduce: Callable[[ReduceAction], Tuple[bool, Optional[str]]]
    execute_tighten_stop: Callable[[TightenStopAction], Tuple[bool, Optional[str]]]


@dataclass
class CallOutcome:
    called: bool
    valid: bool
    skipped_reason: Optional[str] = None
    error: Optional[str] = None
    stop_reason: Optional[str] = None
    request_id: Optional[str] = None
    cost_usd: float = 0.0
    reserved_cost_usd: float = 0.0
    tokens: Dict[str, int] = field(default_factory=dict)
    prompt_version: str = ""
    snapshot: Optional[Dict[str, Any]] = None
    answer: Optional[ParsedAnswer] = None
    raw_answer: Optional[Any] = None
    action_results: List[Dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Main AI Trader Engine
# ---------------------------------------------------------------------------


class AITrader:
    """Orchestrates snapshots, Claude calls, spending, and action dispatch."""

    def __init__(
        self,
        *,
        client: Any,
        state: AgentState,
        risk: Any,
        candle_cache: Any,
        recorder: Any,
        callbacks: Optional[ExecutionCallbacks] = None,
        anthropic_client: Any = None,
        anthropic_client_factory: Optional[Callable[[], Any]] = None,
        state_file: Optional[Path] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        schedule_minute: int = DEFAULT_SCHEDULE_MINUTE,
        mode: Optional[str] = None,
        read_only_state: bool = False,
    ):
        effective_mode = (mode if mode is not None else state.mode) or config.MODE
        validate_paper_mode(effective_mode)
        if getattr(client, "exchange", None) is not None:
            raise ValueError("ai_trader refuses any client with a live Exchange instance.")

        self.mode = ALLOWED_MODE
        self.client = client
        self.state = state
        self.risk = risk
        self.candle_cache = candle_cache
        self.recorder = recorder
        self.callbacks = callbacks
        self._anthropic_client = anthropic_client
        self._anthropic_client_factory = anthropic_client_factory
        self._clock = clock_fn or time.time
        self.schedule_minute = int(schedule_minute)
        self.read_only_state = bool(read_only_state)
        self._state_file = Path(state_file) if state_file is not None else None

        self.spending = SpendingLedger(state_file=state_file)
        self.universe = UniverseManager(state_file=state_file, read_only=self.read_only_state)
        self.ai_state = AIStateStore(state_file=state_file, read_only=self.read_only_state)

        if not self.ai_state.path.is_file() and self._has_prior_ai_activity():
            self.ai_state.mark_missing_after_prior_activity()
            self.state.add_log(
                "[AI] ERROR: ai-state.json is missing despite prior AI activity — "
                "opens paused (closes and stops still work)"
            )
        elif self.ai_state.unreadable:
            self.state.add_log(
                "[AI] ERROR: ai-state.json is damaged/unreadable — "
                "file kept untouched, opens paused (closes and stops still work)"
            )

        self._call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._universe_lock = threading.Lock()
        self._calling_now: bool = False
        self._started_at: float = 0.0
        self._run_epoch: int = 0
        self._shutting_down: bool = False

        self.prompt_version = compute_prompt_version()
        if not self.read_only_state and not self.ai_state.unreadable:
            self._record_version_change_if_needed()
        self.publish_status()

    def _has_prior_ai_activity(self) -> bool:
        """True if the saved bot state holds AI trades. Spending or `ai-check`
        records alone are no reason to block: nothing was traded."""
        with self.state._lock:
            if any(p.signal and p.signal.strategy == AI_STRATEGY_KEY for p in self.state.positions):
                return True
            if any(t.strategy == AI_STRATEGY_KEY for t in self.state.trade_history):
                return True
        return False

    def refresh_universe_if_needed(self) -> List[str]:
        """Refresh the weekly top-15 coin list outside the decision cycle."""
        if not self.universe.needs_refresh(self._now()):
            return self.universe.get_coins()
        if not self._universe_lock.acquire(blocking=False):
            return self.universe.get_coins()
        try:
            return asyncio.run(
                self.universe.refresh_if_needed(self.client, self.candle_cache, self._now())
            )
        finally:
            self._universe_lock.release()

    def _now(self) -> float:
        return float(self._clock())

    def _assert_paper_mode(self) -> None:
        validate_paper_mode(self.mode)
        validate_paper_mode(self.state.mode)
        validate_paper_mode(config.MODE)
        if getattr(self.client, "exchange", None) is not None:
            raise ValueError("ai_trader refuses any client with an Exchange instance.")

    def _record_version_change_if_needed(self) -> None:
        prev = self.ai_state.data.last_prompt_version
        if prev != self.prompt_version:
            if prev and self.recorder is not None:
                self.recorder.record(
                    "ai_version_change",
                    state=self.state,
                    strategy=AI_STRATEGY_KEY,
                    reason="prompt_version_changed",
                    timestamp=self._now(),
                    extra={
                        "old_version": prev,
                        "new_version": self.prompt_version,
                        "model": CLAUDE_MODEL,
                        "effort": CLAUDE_EFFORT,
                    },
                )
                self.state.add_log(
                    f"[AI] Prompt/config version changed: {prev} -> {self.prompt_version} "
                    "(test clock restarts)"
                )
            with self.ai_state._lock:
                self.ai_state.data.last_prompt_version = self.prompt_version
            self.ai_state.save()

    def notify_started(self) -> None:
        with self._state_lock:
            self._run_epoch += 1
            self._started_at = self._now()
        self.publish_status()

    def notify_stopped(self) -> None:
        with self._state_lock:
            self._run_epoch += 1
        self.publish_status()

    def notify_shutdown(self) -> None:
        with self._state_lock:
            self._shutting_down = True
            self._run_epoch += 1

    def _get_anthropic_client(self) -> Any:
        if self._anthropic_client is not None:
            return self._anthropic_client
        if self._anthropic_client_factory is not None:
            self._anthropic_client = self._anthropic_client_factory()
            return self._anthropic_client
        self._anthropic_client = build_anthropic_client()
        return self._anthropic_client

    # ------------------------------------------------------------------
    # Dashboard status snapshot
    # ------------------------------------------------------------------

    def compute_pause_reason(self, now: Optional[float] = None) -> Optional[str]:
        ts = self._now() if now is None else now
        if self.state.mode != ALLOWED_MODE or config.MODE != ALLOWED_MODE:
            return "paper mode only"
        state_err = self.ai_state.health_error()
        if state_err:
            if state_err == "ai_state_not_saved":
                return "AI state file not saved"
            if state_err == "ai_state_missing_after_prior_activity":
                return "AI state file missing"
            return "AI state file unreadable"
        if self.state.drawdown_stopped:
            return "30% drawdown stop"
        if self.state.drawdown_mode == "reduce_only":
            return "15% drawdown reduce-only"
        day_spent, month_spent, unreadable = self.spending.totals(ts)
        if unreadable:
            return "spending file unreadable"
        min_call = estimate_worst_case_cost(0)
        if day_spent + min_call > DAILY_BUDGET_USD:
            return f"daily API budget (${day_spent:.2f}/${DAILY_BUDGET_USD:.0f})"
        if month_spent + min_call > MONTHLY_BUDGET_USD:
            return f"monthly API budget (${month_spent:.2f}/${MONTHLY_BUDGET_USD:.0f})"
        if self.ai_state.data.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            return f"{self.ai_state.data.consecutive_failures} consecutive failed/invalid answers"
        day_start = self.ai_state.data.day_start_equity
        if self.state.account_value > 0 and day_start > 0:
            if check_day_loss_limit(self.state.account_value, day_start):
                return "6% UTC day loss limit"
        if self.ai_state.opened_today_count(ts, self.state) >= MAX_NEW_TRADES_PER_DAY:
            return f"daily trade cap ({MAX_NEW_TRADES_PER_DAY}/{MAX_NEW_TRADES_PER_DAY})"
        return None

    def publish_status(self, now: Optional[float] = None) -> Dict[str, Any]:
        ts = self._now() if now is None else now
        day_spent, month_spent, unreadable = self.spending.totals(ts)
        pause_reason = self.compute_pause_reason(ts)
        next_call = next_scheduled_call_time(
            ts, self.ai_state.data.last_call_hour_key, self.schedule_minute
        )
        status = {
            "last_decision_time": self.ai_state.data.last_decision_time,
            "last_decision_summary": self.ai_state.data.last_decision_summary,
            "next_call_time": next_call,
            "spend_today_usd": day_spent,
            "daily_budget_usd": DAILY_BUDGET_USD,
            "spend_month_usd": month_spent,
            "monthly_budget_usd": MONTHLY_BUDGET_USD,
            "spending_unreadable": unreadable,
            "trades_today": self.ai_state.opened_today_count(ts, self.state),
            "max_trades_per_day": MAX_NEW_TRADES_PER_DAY,
            "paused": pause_reason is not None,
            "pause_reason": pause_reason or "",
            "consecutive_failures": self.ai_state.data.consecutive_failures,
            "calling_now": self._calling_now,
            "prompt_version": self.prompt_version,
            "allowed_coins_count": len(self.universe.get_coins()),
        }
        self.state.ai_status = status
        return status

    # ------------------------------------------------------------------
    # Snapshot construction
    # ------------------------------------------------------------------

    @staticmethod
    def _compact_num(val: float, decimals: int = 4) -> float:
        if not math.isfinite(val):
            return 0.0
        if abs(val) >= 1000:
            return round(val, 2)
        if abs(val) >= 1:
            return round(val, decimals)
        return float(f"{val:.5g}")

    async def _fetch_coin_slow_data(
        self,
        coin: str,
        sem: asyncio.Semaphore,
    ) -> Tuple[str, List[dict], List[dict], List[dict], Optional[float]]:
        """Phase 1 (slow): fetch 5m/1h/1d candles and l2Book spread under shared rate budget."""
        candles_5m: List[dict] = []
        candles_1h: List[dict] = []
        candles_1d: List[dict] = []
        spread_bps: Optional[float] = None

        async def _get_candles(interval: str, count: int) -> List[dict]:
            if self.candle_cache is None:
                return []
            await _pace_weight(self.client)
            try:
                return await self.candle_cache.get(coin, interval, count)
            except Exception:
                return []

        async def _get_spread() -> Optional[float]:
            await _pace_weight(self.client)
            try:
                l2_fn = getattr(self.client, "_fetch_l2_book", None)
                if callable(l2_fn):
                    book = await asyncio.to_thread(l2_fn, coin)
                elif getattr(self.client, "info", None) is not None and hasattr(self.client.info, "l2_snapshot"):
                    book = await asyncio.to_thread(self.client.info.l2_snapshot, coin)
                else:
                    book = None
                if isinstance(book, dict) and isinstance(book.get("levels"), list) and len(book["levels"]) == 2:
                    bids, asks = book["levels"][0], book["levels"][1]
                    if bids and asks:
                        bid = float(bids[0]["px"])
                        ask = float(asks[0]["px"])
                        mid = (bid + ask) / 2.0
                        if mid > 0 and ask >= bid:
                            return round((ask - bid) / mid * 10000.0, 2)
            except Exception:
                pass
            return None

        async with sem:
            candles_5m, candles_1h, candles_1d, spread_bps = await asyncio.gather(
                _get_candles("5m", 295),
                _get_candles("1h", 175),
                _get_candles("1d", 15),
                _get_spread(),
            )
        return coin, candles_5m, candles_1h, candles_1d, spread_bps

    def _assemble_coin_market(
        self,
        coin: str,
        price: float,
        now_ms: int,
        ctx: dict,
        in_allowed: bool,
        candles_5m: Sequence[dict],
        candles_1h: Sequence[dict],
        candles_1d: Sequence[dict],
        spread_bps: Optional[float],
    ) -> Dict[str, Any]:
        metrics = compute_candle_metrics(
            price=price,
            now_ms=now_ms,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_1d=candles_1d,
        )

        funding_raw = ctx.get("funding")
        funding_hr_pct = None
        if funding_raw is not None:
            try:
                funding_hr_pct = round(float(funding_raw) * 100.0, 5)
            except (TypeError, ValueError):
                funding_hr_pct = None

        oi_usd = None
        if ctx.get("openInterest") is not None:
            try:
                oi_usd = int(round(float(ctx["openInterest"]) * price))
            except (TypeError, ValueError):
                oi_usd = None

        return {
            "coin": coin,
            "allowed": in_allowed,
            "px": self._compact_num(price),
            "chg_1h_pct": metrics["chg_1h_pct"],
            "chg_24h_pct": metrics["chg_24h_pct"],
            "chg_7d_pct": metrics["chg_7d_pct"],
            "vol_1d_pct": metrics["vol_1d_pct"],
            "hi_24h": metrics["hi_24h"],
            "lo_24h": metrics["lo_24h"],
            "hi_7d": metrics["hi_7d"],
            "lo_7d": metrics["lo_7d"],
            "vol_24h_vs_7d": metrics["vol_24h_vs_7d"],
            "closes_24h": metrics["closes_24h"],
            "funding_hr_pct": funding_hr_pct,
            "oi_usd": oi_usd,
            "spread_bps": spread_bps,
        }

    async def build_snapshot(
        self,
        *,
        now: Optional[float] = None,
        refresh_market_data: bool = True,
        events: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Dict[str, float]]:
        """Build the compact input snapshot: slow parts first, fast parts last.

        Phase 1: ensure coin list is available (weekly refresh happens outside
                 the decision cycle; only cold-boot fetches inline), then fetch
                 candles & L2 spreads concurrently within the shared rate cap.
        Phase 2: read live prices, funding, and equity LAST, and count snapshot
                 freshness (`built_at`, `as_of_utc`) from here.
        """
        # Cold boot only: if a coin list already exists, never block the cycle
        # on a weekly refresh (run_ai_trader refreshes it in the background).
        allowed_coins = self.universe.get_coins()
        if not allowed_coins:
            allowed_coins = await self.universe.refresh_if_needed(
                self.client, self.candle_cache, self._now() if now is None else float(now)
            )
        if not allowed_coins:
            return None, "no_allowed_coins", {}

        with self.state._lock:
            open_positions: List[ActivePosition] = list(self.state.positions)
            trade_history: List[TradeRecord] = list(self.state.trade_history)
            peak_equity = float(self.state.peak_equity)
            drawdown_mode = str(self.state.drawdown_mode)
            drawdown_stopped = bool(self.state.drawdown_stopped)
            untracked_notional = float(self.state.untracked_notional)

        open_coins = [p.coin for p in open_positions]
        all_coins = list(dict.fromkeys(list(allowed_coins) + open_coins))

        # --- Phase 1 (slow): candles + L2 books with bounded concurrency ---
        sem = asyncio.Semaphore(_SNAPSHOT_CONCURRENCY)
        slow_results = await asyncio.gather(
            *(self._fetch_coin_slow_data(coin, sem) for coin in all_coins)
        )
        slow_by_coin = {
            coin: (c5m, c1h, c1d, sbps)
            for coin, c5m, c1h, c1d, sbps in slow_results
        }

        # --- Phase 2 (fast, LAST): live prices, funding/OI, and equity ---
        prices: Dict[str, float] = {}
        prices_read_at: float = 0.0
        funding_rates: Dict[str, float] = {}
        funding_read_at: float = 0.0
        ctxs_by_coin: Dict[str, dict] = {}
        equity: float = 0.0
        free_margin: float = 0.0
        equity_read_at: float = 0.0

        if refresh_market_data:
            async def _read_prices() -> Tuple[Dict[str, float], float]:
                try:
                    p = await self.client.get_exchange_prices()
                    return (p, self._now()) if p else ({}, 0.0)
                except Exception as exc:
                    logger.warning("AI snapshot price read failed: %s", exc)
                    return {}, 0.0

            async def _read_meta() -> Tuple[Dict[str, dict], Dict[str, float], float]:
                try:
                    meta = await self.client.get_meta_and_asset_ctxs()
                    ctxs: Dict[str, dict] = {}
                    fr: Dict[str, float] = {}
                    if meta and isinstance(meta, (list, tuple)) and len(meta) >= 2:
                        for asset, ctx in zip(meta[0].get("universe") or [], meta[1] or []):
                            c = asset.get("name")
                            if c in all_coins:
                                ctxs[c] = ctx
                                if ctx.get("funding") is not None:
                                    fr[c] = float(ctx["funding"])
                    return ctxs, fr, (self._now() if fr else 0.0)
                except Exception as exc:
                    logger.warning("AI snapshot funding read failed: %s", exc)
                    return {}, {}, 0.0

            async def _read_equity() -> Tuple[float, float, float]:
                try:
                    eq, avail = await self.client.get_equity()
                    return (eq, avail, self._now()) if eq > 0 else (0.0, 0.0, 0.0)
                except Exception as exc:
                    logger.warning("AI snapshot equity read failed: %s", exc)
                    return 0.0, 0.0, 0.0

            (prices, prices_read_at), (ctxs_by_coin, funding_rates, funding_read_at), (equity, free_margin, equity_read_at) = (
                await asyncio.gather(_read_prices(), _read_meta(), _read_equity())
            )
            ts = min(prices_read_at, funding_read_at, equity_read_at) if (
                prices_read_at > 0 and funding_read_at > 0 and equity_read_at > 0
            ) else (self._now() if now is None else float(now))
        else:
            ts = self._now() if now is None else float(now)
            with self.state._lock:
                prices = dict(self.state.prices)
                prices_read_at = float(self.state.prices_updated_wall)
                funding_rates = dict(self.state.funding_rates)
                funding_read_at = float(self.state.funding_updated)
                equity = float(self.state.account_value)
                free_margin = float(self.state.available_margin)
                equity_read_at = float(self.state.equity_updated_wall)
                for c in all_coins:
                    ctxs_by_coin[c] = {
                        "funding": funding_rates.get(c),
                        "openInterest": self.state.open_interest.get(c),
                    }

        freshness_now = self._now() if now is None else float(now)
        freshness_err = check_input_freshness(
            now=freshness_now,
            equity=equity,
            equity_read_at=equity_read_at,
            prices=prices,
            prices_read_at=prices_read_at,
            funding_rates=funding_rates,
            funding_read_at=funding_read_at,
            required_coins=all_coins,
        )
        if freshness_err:
            return None, freshness_err, {}

        # Roll UTC day baseline equity (open positions included, saved to disk).
        # Skipped when read_only_state or damaged ai-state.json.
        self.ai_state.roll_day(ts, equity, equity_fresh=True)
        day_start_equity = self.ai_state.data.day_start_equity or equity

        peak = max(peak_equity, equity)
        drawdown_pct = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        day_pnl_usd = equity - day_start_equity
        day_pnl_pct = (day_pnl_usd / day_start_equity * 100.0) if day_start_equity > 0 else 0.0

        current_total_notional = sum(
            p.size * (prices.get(p.coin) or p.current_price or p.entry_price)
            for p in open_positions
        ) + max(0.0, untracked_notional)
        opened_today = self.ai_state.opened_today_count(ts, self.state)
        day_loss_room = max(
            0.0,
            MAX_DAY_LOSS_PCT * day_start_equity - max(0.0, day_start_equity - equity),
        )

        allowed_set = set(allowed_coins)
        now_ms = int(ts * 1000)
        markets = []
        snapshot_prices: Dict[str, float] = {}
        for coin in all_coins:
            px = float(prices[coin])
            snapshot_prices[coin] = px
            c5m, c1h, c1d, sbps = slow_by_coin.get(coin, ([], [], [], None))
            markets.append(
                self._assemble_coin_market(
                    coin,
                    px,
                    now_ms,
                    ctxs_by_coin.get(coin, {}),
                    in_allowed=(coin in allowed_set),
                    candles_5m=c5m,
                    candles_1h=c1h,
                    candles_1d=c1d,
                    spread_bps=sbps,
                )
            )

        open_pos_blocks = []
        for p in open_positions:
            cur_px = snapshot_prices.get(p.coin, p.current_price or p.entry_price)
            notional = p.size * cur_px
            upnl = (
                (cur_px - p.entry_price) * p.size
                if p.side == "long"
                else (p.entry_price - cur_px) * p.size
            )
            cost_basis = p.entry_price * p.size
            upnl_pct = (upnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
            max_hold_sec = p.max_hold_seconds if p.max_hold_seconds > 0 else MAX_HOLD_HOURS * 3600.0
            max_hold_sec = min(max_hold_sec, MAX_HOLD_HOURS * 3600.0)
            time_left_hr = max(0.0, (p.entry_time + max_hold_sec - ts) / 3600.0)
            open_pos_blocks.append(
                {
                    "coin": p.coin,
                    "side": p.side,
                    "size": self._compact_num(p.size, 6),
                    "notional_usd": round(notional, 2),
                    "entry_px": self._compact_num(p.entry_price),
                    "cur_px": self._compact_num(cur_px),
                    "upnl_usd": round(upnl, 2),
                    "upnl_pct": round(upnl_pct, 2),
                    "stop_px": self._compact_num(p.stop_loss_price),
                    "target_px": self._compact_num(p.take_profit_price),
                    "opened_at": utc_iso(p.entry_time) if p.entry_time > 0 else "",
                    "time_left_hr": round(time_left_hr, 2),
                    "in_allowed": p.coin in allowed_set,
                    "trade_id": p.trade_id,
                    "plan": p.plan or (p.signal.plan if p.signal else ""),
                }
            )

        seen_ids = set(self.ai_state.data.seen_closed_trade_ids)
        ai_closed = [t for t in trade_history if t.strategy == AI_STRATEGY_KEY][-MAX_CLOSED_TRADES_IN_INPUT:]
        unseen_closed_ids: List[str] = []
        closed_blocks = []
        for t in ai_closed:
            tid = t.trade_id or f"tr:{t.coin}:{t.exit_time}"
            close_key = f"{tid}:{t.exit_time:.6f}"
            is_new = close_key not in seen_ids
            if is_new:
                unseen_closed_ids.append(close_key)
            closed_blocks.append(
                {
                    "trade_id": tid,
                    "coin": t.coin,
                    "side": t.side,
                    "entry_px": self._compact_num(t.entry_price),
                    "exit_px": self._compact_num(t.exit_price),
                    "size": self._compact_num(t.size, 6),
                    "pnl_usd": round(t.pnl, 2),
                    "fees_usd": round(t.fees, 4),
                    "exit_reason": t.exit_reason,
                    "closed_at": utc_iso(t.exit_time) if t.exit_time > 0 else "",
                    "closed_since_last_call": is_new,
                    "plan": t.plan or (t.signal.plan if t.signal else ""),
                }
            )

        snapshot: Dict[str, Any] = {
            "as_of_utc": utc_iso(ts),
            "built_at": ts,
            "prompt_version": self.prompt_version,
            "timestamps": {
                "equity_read_at": utc_iso(equity_read_at),
                "prices_read_at": utc_iso(prices_read_at),
                "funding_read_at": utc_iso(funding_read_at),
            },
            "account": {
                "equity_usd": round(equity, 2),
                "peak_equity_usd": round(peak, 2),
                "drawdown_pct": round(drawdown_pct, 2),
                "drawdown_mode": "stopped" if drawdown_stopped else drawdown_mode,
                "day_start_equity_usd": round(day_start_equity, 2),
                "day_pnl_usd": round(day_pnl_usd, 2),
                "day_pnl_pct": round(day_pnl_pct, 2),
                "free_margin_usd": round(free_margin, 2),
                "limits_left": {
                    "open_positions_left": max(0, MAX_OPEN_POSITIONS - len(open_positions)),
                    "trades_today_left": max(0, MAX_NEW_TRADES_PER_DAY - opened_today),
                    "total_notional_left_usd": round(
                        max(0.0, MAX_TOTAL_LEVERAGE * equity - current_total_notional), 2
                    ),
                    "max_coin_notional_usd": round(MAX_COIN_LEVERAGE * equity, 2),
                    "max_risk_per_trade_usd": round(MAX_RISK_PER_TRADE_PCT * equity, 2),
                    "day_loss_room_usd": round(day_loss_room, 2),
                },
            },
            "allowed_coins": list(allowed_coins),
            "markets": markets,
            "open_positions": open_pos_blocks,
            "refused_actions": list(self.ai_state.data.refused_actions[-MAX_REFUSALS_IN_INPUT:]),
            "lessons": list(self.ai_state.data.lessons[-MAX_LESSONS_IN_INPUT:]),
            "closed_trades": closed_blocks,
            "trades_closed_since_last_call": len(unseen_closed_ids),
            "unseen_closed_trade_ids": unseen_closed_ids,
            "events": list(events) if events else [],
        }

        # Enforce <= 8,000 estimated tokens (strict upper bound on real tokens)
        # by dropping oldest history first and recording what was cut.
        system_prompt = build_system_prompt()
        schema = build_response_schema()
        user_msg = format_user_message(snapshot)
        est_tok = estimate_input_tokens(system_prompt, user_msg, schema)
        if est_tok > MAX_INPUT_TOKENS_EST:
            dropped: Dict[str, int] = {}
            for field_name in ("closed_trades", "lessons", "refused_actions"):
                while snapshot[field_name] and est_tok > MAX_INPUT_TOKENS_EST:
                    snapshot[field_name] = snapshot[field_name][1:]
                    dropped[f"{field_name}_dropped"] = dropped.get(f"{field_name}_dropped", 0) + 1
                    snapshot["truncated"] = dict(dropped)
                    user_msg = format_user_message(snapshot)
                    est_tok = estimate_input_tokens(system_prompt, user_msg, schema)

        return snapshot, None, snapshot_prices

    # ------------------------------------------------------------------
    # Single Claude API call (with reservation, error typing & validation)
    # ------------------------------------------------------------------

    def _invoke_claude(
        self,
        snapshot: Dict[str, Any],
        *,
        now: float,
    ) -> Tuple[Optional[ParsedAnswer], Dict[str, Any]]:
        """Reserve budget, invoke Claude once with exact SDK params, settle usage, validate."""
        system_prompt = build_system_prompt()
        schema = build_response_schema()
        user_message = format_user_message(snapshot)
        est_in_tokens = estimate_input_tokens(system_prompt, user_message, schema)
        worst_cost = estimate_worst_case_cost(est_in_tokens, CLAUDE_MAX_TOKENS)

        res_id, budget_err = self.spending.reserve(worst_cost, now)
        if res_id is None:
            return None, {
                "called": False,
                "skipped_reason": budget_err or "budget_blocked",
                "reserved_cost_usd": worst_cost,
                "cost_usd": 0.0,
                "tokens": {},
                "stop_reason": None,
                "request_id": None,
                "raw_answer": None,
                "error": budget_err,
            }

        try:
            sdk = self._get_anthropic_client()
        except Exception as exc:
            # Failed before any network request -> release reservation.
            self.spending.release_unbilled(res_id)
            return None, {
                "called": False,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": 0.0,
                "tokens": {},
                "stop_reason": None,
                "request_id": None,
                "raw_answer": None,
                "error": f"client_init_error:{str(exc)[:160]}",
            }

        request_kwargs = {
            "model": CLAUDE_MODEL,
            "max_tokens": CLAUDE_MAX_TOKENS,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_message}],
            "output_config": {
                "effort": CLAUDE_EFFORT,
                "format": {
                    "type": "json_schema",
                    "schema": schema,
                },
            },
        }

        request_id: Optional[str] = None
        stop_reason: Optional[str] = None
        raw_answer: Any = None
        usage_tokens: Dict[str, int] = {}
        cost_usd = worst_cost

        try:
            messages_api = sdk.messages
            if hasattr(messages_api, "with_raw_response"):
                raw_resp = messages_api.with_raw_response.create(**request_kwargs)
                request_id = getattr(raw_resp, "request_id", None)
                message = raw_resp.parse()
            else:
                message = messages_api.create(**request_kwargs)
                request_id = getattr(message, "_request_id", None) or getattr(message, "id", None)
        except anthropic.AuthenticationError as exc:
            self.spending.release_unbilled(res_id)
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": 0.0,
                "tokens": {},
                "stop_reason": None,
                "request_id": getattr(exc, "request_id", None),
                "raw_answer": None,
                "error": f"auth_error:{str(exc)[:160]}",
            }
        except anthropic.PermissionDeniedError as exc:
            self.spending.release_unbilled(res_id)
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": 0.0,
                "tokens": {},
                "stop_reason": None,
                "request_id": getattr(exc, "request_id", None),
                "raw_answer": None,
                "error": f"permission_error:{str(exc)[:160]}",
            }
        except anthropic.RateLimitError as exc:
            self.spending.release_unbilled(res_id)
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": 0.0,
                "tokens": {},
                "stop_reason": None,
                "request_id": getattr(exc, "request_id", None),
                "raw_answer": None,
                "error": f"rate_limit_error:{str(exc)[:160]}",
            }
        except anthropic.APIStatusError as exc:
            status_code = getattr(exc, "status_code", 0)
            if status_code in (400, 404, 413, 422):
                self.spending.release_unbilled(res_id)
                cost_usd = 0.0
            # For 5xx / 529, keep reservation booked conservatively.
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": cost_usd,
                "tokens": {},
                "stop_reason": None,
                "request_id": getattr(exc, "request_id", None),
                "raw_answer": None,
                "error": f"api_status_error({status_code}):{str(exc)[:140]}",
            }
        except anthropic.APITimeoutError as exc:
            # Timeout: server may still have generated tokens; keep reservation booked.
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": worst_cost,
                "tokens": {},
                "stop_reason": None,
                "request_id": None,
                "raw_answer": None,
                "error": f"timeout_error:{str(exc)[:160]}",
            }
        except anthropic.APIConnectionError as exc:
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": worst_cost,
                "tokens": {},
                "stop_reason": None,
                "request_id": None,
                "raw_answer": None,
                "error": f"connection_error:{str(exc)[:160]}",
            }
        except anthropic.AnthropicError as exc:
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": worst_cost,
                "tokens": {},
                "stop_reason": None,
                "request_id": getattr(exc, "request_id", None),
                "raw_answer": None,
                "error": f"anthropic_error:{str(exc)[:160]}",
            }
        except Exception as exc:
            return None, {
                "called": True,
                "skipped_reason": None,
                "reserved_cost_usd": worst_cost,
                "cost_usd": worst_cost,
                "tokens": {},
                "stop_reason": None,
                "request_id": None,
                "raw_answer": None,
                "error": f"unexpected_error:{str(exc)[:160]}",
            }

        # Book real usage including cache fields.
        usage = getattr(message, "usage", None)
        if usage is not None:
            cost_usd, usage_tokens = calculate_usage_cost(usage)
            self.spending.settle(res_id, cost_usd, tokens=usage_tokens)
        else:
            # Missing usage object: keep worst-case reservation booked conservatively.
            cost_usd = worst_cost

        stop_reason = getattr(message, "stop_reason", None)
        content = getattr(message, "content", None)
        if request_id is None:
            request_id = getattr(message, "id", None)

        parsed, val_err = parse_and_validate_answer(stop_reason, content)
        if parsed is not None:
            raw_answer = parsed.raw_dict
        else:
            raw_answer = _safe_content_preview(content)

        return parsed, {
            "called": True,
            "skipped_reason": None,
            "reserved_cost_usd": worst_cost,
            "cost_usd": cost_usd,
            "tokens": usage_tokens,
            "stop_reason": stop_reason,
            "request_id": request_id,
            "raw_answer": raw_answer,
            "error": val_err,
        }

    # ------------------------------------------------------------------
    # Full scheduled / event cycle
    # ------------------------------------------------------------------

    def is_hourly_due(self, now: Optional[float] = None) -> Tuple[bool, str]:
        ts = self._now() if now is None else float(now)
        with self._state_lock:
            started = self._started_at
        if not self.state.is_running or self._shutting_down or started <= 0:
            return False, ""
        return is_hourly_call_due(
            ts, started, self.ai_state.data.last_call_hour_key, self.schedule_minute
        )

    def run_scheduled_if_due(self) -> Optional[CallOutcome]:
        """Run one hourly call if due and started. Never runs two calls at once."""
        due, slot_key = self.is_hourly_due()
        if not due:
            return None
        return self.run_cycle(trigger="hourly", slot_key=slot_key)

    def request_event_call(self, events: List[Dict[str, Any]]) -> Optional[CallOutcome]:
        """Entry point for part-2 news events (<=10/day, >=10 min apart). Unused in part 1."""
        if not events:
            return None
        now = self._now()
        today = utc_day_key(now)
        extra_today = self.ai_state.data.extra_calls_by_day.get(today, 0)
        ok, reason = can_run_extra_event_call(
            now, extra_today, self.ai_state.data.last_extra_call_time
        )
        if not ok:
            self.state.add_log(f"[AI] Event call skipped: {reason}")
            return CallOutcome(called=False, valid=False, skipped_reason=reason, prompt_version=self.prompt_version)
        outcome = self.run_cycle(trigger="event", events=events)
        if outcome.called:
            with self.ai_state._lock:
                self.ai_state.data.extra_calls_by_day[today] = extra_today + 1
                self.ai_state.data.last_extra_call_time = now
            self.ai_state.save()
        return outcome

    def run_cycle(
        self,
        *,
        trigger: str = "hourly",
        slot_key: Optional[str] = None,
        events: Optional[List[Dict[str, Any]]] = None,
        refresh_market_data: bool = True,
    ) -> CallOutcome:
        """Build snapshot, call Claude once, validate, execute allowed actions, record everything."""
        self._assert_paper_mode()
        if not self._call_lock.acquire(blocking=False):
            return CallOutcome(
                called=False,
                valid=False,
                skipped_reason="call_in_progress",
                prompt_version=self.prompt_version,
            )

        try:
            with self._state_lock:
                start_epoch = self._run_epoch
                if not self.state.is_running or self._shutting_down:
                    return CallOutcome(
                        called=False,
                        valid=False,
                        skipped_reason="stopped",
                        prompt_version=self.prompt_version,
                    )
            self._calling_now = True
            self.publish_status()

            snapshot, skip_reason, snapshot_prices = asyncio.run(
                self.build_snapshot(
                    refresh_market_data=refresh_market_data,
                    events=events,
                )
            )
            now = self._now()
            if snapshot is None:
                self.state.add_log(f"[AI] Call skipped ({skip_reason})")
                return CallOutcome(
                    called=False,
                    valid=False,
                    skipped_reason=skip_reason,
                    prompt_version=self.prompt_version,
                )

            # Mark slot BEFORE the API call so a crash or restart within the same
            # hour will not trigger a second hourly call.
            if trigger == "hourly" and slot_key:
                with self.ai_state._lock:
                    self.ai_state.data.last_call_hour_key = slot_key
                    self.ai_state.data.last_call_time = now
                self.ai_state.save()

            snapshot_time = float(snapshot["built_at"])
            parsed, meta = self._invoke_claude(snapshot, now=self._now())
            answer_time = self._now()

            if not meta["called"] and meta.get("skipped_reason"):
                self.state.add_log(f"[AI] Call skipped: {meta['skipped_reason']}")
                self.publish_status()
                return CallOutcome(
                    called=False,
                    valid=False,
                    skipped_reason=meta["skipped_reason"],
                    reserved_cost_usd=meta["reserved_cost_usd"],
                    prompt_version=self.prompt_version,
                    snapshot=snapshot,
                )

            # Check if Stop was pressed while the API call was in flight.
            with self._state_lock:
                stopped_during_call = (
                    not self.state.is_running
                    or self._shutting_down
                    or self._run_epoch != start_epoch
                )

            action_results: List[Dict[str, Any]] = []
            valid = parsed is not None

            if not valid:
                with self.ai_state._lock:
                    self.ai_state.data.consecutive_failures += 1
                    fails = self.ai_state.data.consecutive_failures
                    self.ai_state.data.last_decision_time = answer_time
                    self.ai_state.data.last_decision_summary = f"invalid/failed ({meta.get('error')})"
                self.ai_state.save()
                self.state.add_log(
                    f"[AI] Call failed/invalid ({meta.get('error')}) "
                    f"[failures={fails}/{MAX_CONSECUTIVE_FAILURES}]"
                )
                if fails >= MAX_CONSECUTIVE_FAILURES:
                    self.state.add_log(
                        f"[AI] ALERT: {fails} consecutive failed/invalid answers — "
                        "new opens paused until a valid answer arrives"
                    )
            else:
                # Valid answer resets consecutive failure counter.
                with self.ai_state._lock:
                    self.ai_state.data.consecutive_failures = 0
                    self.ai_state.data.last_decision_time = answer_time
                    self.ai_state.data.last_decision_summary = (
                        f"{len(parsed.actions)} action(s) | {parsed.market_view[:80]}"
                    )
                self.ai_state.save()

                if stopped_during_call:
                    self.state.add_log(
                        "[AI] Stopped during API call — answer recorded, actions NOT carried out"
                    )
                    for act in parsed.actions:
                        action_results.append(
                            {
                                "action": asdict(act),
                                "status": "skipped",
                                "reason": "stopped_during_call",
                            }
                        )
                else:
                    # Handle lessons (only allowed for trades closed since last call).
                    unseen_closed = list(snapshot.get("unseen_closed_trade_ids") or [])
                    if parsed.lessons:
                        if unseen_closed:
                            self.ai_state.add_lessons(answer_time, parsed.lessons, unseen_closed)
                        else:
                            self.ai_state.add_refusal(
                                answer_time,
                                "lesson",
                                "",
                                "no_trades_closed_since_last_call",
                                f"{len(parsed.lessons)} lesson(s) ignored",
                            )
                    if unseen_closed:
                        self.ai_state.mark_closed_trades_seen(unseen_closed)

                    action_results = self._execute_answer(
                        parsed,
                        snapshot_time=snapshot_time,
                        answer_time=answer_time,
                        snapshot_prices=snapshot_prices,
                    )

            # Record EVERY call with full audit payload (replayable for random-trader benchmark).
            if self.recorder is not None:
                self.recorder.record(
                    "ai_call",
                    state=self.state,
                    strategy=AI_STRATEGY_KEY,
                    reason=meta.get("error") or ("stopped_during_call" if stopped_during_call else "ok"),
                    timestamp=answer_time,
                    extra={
                        "prompt_version": self.prompt_version,
                        "model": CLAUDE_MODEL,
                        "effort": CLAUDE_EFFORT,
                        "trigger": trigger,
                        "tokens": meta["tokens"],
                        "cost_usd": meta["cost_usd"],
                        "reserved_cost_usd": meta["reserved_cost_usd"],
                        "stop_reason": meta["stop_reason"],
                        "request_id": meta["request_id"],
                        "valid": valid,
                        "stopped_during_call": stopped_during_call,
                        "input": snapshot,
                        "answer": meta["raw_answer"],
                        "action_results": action_results,
                    },
                )

            return CallOutcome(
                called=True,
                valid=valid,
                error=meta.get("error"),
                stop_reason=meta.get("stop_reason"),
                request_id=meta.get("request_id"),
                cost_usd=meta["cost_usd"],
                reserved_cost_usd=meta["reserved_cost_usd"],
                tokens=meta["tokens"],
                prompt_version=self.prompt_version,
                snapshot=snapshot,
                answer=parsed,
                raw_answer=meta["raw_answer"],
                action_results=action_results,
            )
        finally:
            self._calling_now = False
            self.publish_status()
            self._call_lock.release()

    def _live_eval_context(
        self,
        *,
        snapshot_time: float,
        answer_time: float,
        snapshot_prices: Dict[str, float],
        current_prices: Dict[str, float],
        tradeable: Set[str],
    ) -> EvalContext:
        now = self._now()
        with self.state._lock:
            pos_map: Dict[str, PositionView] = {}
            for p in self.state.positions:
                pos_map[p.coin] = PositionView(
                    coin=p.coin,
                    side=p.side,
                    size=float(p.size),
                    entry_price=float(p.entry_price),
                    current_price=float(current_prices.get(p.coin) or p.current_price or p.entry_price),
                    stop_loss_price=float(p.stop_loss_price),
                    take_profit_price=float(p.take_profit_price),
                    entry_time=float(p.entry_time),
                    max_hold_seconds=float(p.max_hold_seconds or MAX_HOLD_HOURS * 3600.0),
                    trade_id=p.trade_id,
                    plan=p.plan,
                )
            equity = float(self.state.account_value)
            peak_equity = float(self.state.peak_equity)
            drawdown_stopped = bool(self.state.drawdown_stopped)
            drawdown_mode = str(self.state.drawdown_mode)
            unmanaged = set(self.state.untracked_coins | self.state.reconciliation_ignored)
            closing = set(self.state.closing)
            untracked_notional = float(self.state.untracked_notional)
            avail_margin = float(self.state.available_margin)

        day_start = self.ai_state.data.day_start_equity
        opened_today = self.ai_state.opened_today_count(now, self.state)

        return EvalContext(
            mode=self.state.mode,
            now=now,
            snapshot_time=snapshot_time,
            answer_time=answer_time,
            equity=equity,
            peak_equity=peak_equity,
            day_start_equity=day_start,
            drawdown_stopped=drawdown_stopped,
            drawdown_mode=drawdown_mode,
            opened_today=opened_today,
            consecutive_failures=self.ai_state.data.consecutive_failures,
            allowed_coins=set(self.universe.get_coins()),
            tradeable_coins=tradeable,
            unmanaged_coins=unmanaged,
            closing_coins=closing,
            untracked_notional=untracked_notional,
            snapshot_prices=dict(snapshot_prices),
            current_prices=dict(current_prices),
            positions=pos_map,
            available_margin=avail_margin,
            ai_state_error=self.ai_state.health_error(),
        )

    def _record_action_refusal(self, act: ParsedAction, reason: str) -> Dict[str, Any]:
        now = self._now()
        summary = f"{act.type} {act.coin}"
        self.ai_state.add_refusal(now, act.type, act.coin, reason, summary)
        self.state.add_log(f"[AI] Refused {act.type} {act.coin}: {reason}")
        if self.recorder is not None:
            self.recorder.record(
                "refusal",
                state=self.state,
                coin=act.coin,
                strategy=AI_STRATEGY_KEY,
                direction=act.side.upper() if isinstance(act, OpenAction) else None,
                reason=reason,
                timestamp=now,
                extra={"action_type": act.type, "prompt_version": self.prompt_version},
            )
        return {"action": asdict(act), "status": "refused", "reason": reason}

    def _execute_answer(
        self,
        answer: ParsedAnswer,
        *,
        snapshot_time: float,
        answer_time: float,
        snapshot_prices: Dict[str, float],
    ) -> List[Dict[str, Any]]:
        """Execute closes, reductions, stop tightenings first, then opens in order.

        Every single action is re-checked against LIVE post-previous-action state.
        """
        self._assert_paper_mode()
        if self.callbacks is None:
            raise RuntimeError("AITrader has no ExecutionCallbacks configured")

        results: List[Dict[str, Any]] = []
        closes = [a for a in answer.actions if isinstance(a, CloseAction)]
        reduces = [a for a in answer.actions if isinstance(a, ReduceAction)]
        tightens = [a for a in answer.actions if isinstance(a, TightenStopAction)]
        opens = [a for a in answer.actions if isinstance(a, OpenAction)]

        closed_coins: Set[str] = set()
        reduced_coins: Set[str] = set()
        tightened_coins: Set[str] = set()

        def _fetch_prices() -> Dict[str, float]:
            try:
                return asyncio.run(self.client.get_exchange_prices())
            except Exception:
                with self.state._lock:
                    return dict(self.state.prices)

        def _fetch_tradeable() -> Set[str]:
            try:
                return set(asyncio.run(self.client.tradeable_coins()))
            except Exception:
                return set()

        # 1. Closes first
        for act in closes:
            if act.coin in closed_coins:
                results.append(self._record_action_refusal(act, "duplicate_action"))
                continue
            with self.state._lock:
                has_pos = any(p.coin == act.coin for p in self.state.positions)
            if not has_pos:
                results.append(self._record_action_refusal(act, "no_open_position"))
                continue
            ok, err = self.callbacks.execute_close(act)
            if ok:
                closed_coins.add(act.coin)
                results.append({"action": asdict(act), "status": "executed", "reason": None})
            else:
                results.append(self._record_action_refusal(act, err or "close_failed"))

        # 2. Reductions second
        for act in reduces:
            if act.coin in closed_coins:
                results.append(self._record_action_refusal(act, "contradictory_action"))
                continue
            if act.coin in reduced_coins:
                results.append(self._record_action_refusal(act, "duplicate_action"))
                continue
            with self.state._lock:
                has_pos = any(p.coin == act.coin for p in self.state.positions)
            if not has_pos:
                results.append(self._record_action_refusal(act, "no_open_position"))
                continue
            if not (0.0 < act.percent < 100.0):
                results.append(self._record_action_refusal(act, "reduce_percent_out_of_range"))
                continue
            ok, err = self.callbacks.execute_reduce(act)
            if ok:
                reduced_coins.add(act.coin)
                results.append({"action": asdict(act), "status": "executed", "reason": None})
            else:
                results.append(self._record_action_refusal(act, err or "reduce_failed"))

        # 3. Stop tightenings third
        for act in tightens:
            if act.coin in closed_coins:
                results.append(self._record_action_refusal(act, "contradictory_action"))
                continue
            if act.coin in tightened_coins:
                results.append(self._record_action_refusal(act, "duplicate_action"))
                continue
            cur_prices = _fetch_prices()
            with self.state._lock:
                pos = next((p for p in self.state.positions if p.coin == act.coin), None)
            if pos is None:
                results.append(self._record_action_refusal(act, "no_open_position"))
                continue
            cur_px = cur_prices.get(act.coin) or pos.current_price
            err = check_tighten_stop(pos.side, pos.stop_loss_price, act.new_stop_price, cur_px)
            if err:
                results.append(self._record_action_refusal(act, err))
                continue
            ok, exec_err = self.callbacks.execute_tighten_stop(act)
            if ok:
                tightened_coins.add(act.coin)
                results.append({"action": asdict(act), "status": "executed", "reason": None})
            else:
                results.append(self._record_action_refusal(act, exec_err or "tighten_stop_failed"))

        # 4. Opens last, in given order, each re-checked against live state after prior action
        touched = closed_coins | reduced_coins | tightened_coins
        tradeable = _fetch_tradeable() if opens else set()
        for act in opens:
            # Refresh live equity & prices before every single open!
            try:
                eq, avail = asyncio.run(self.client.get_equity())
                if eq > 0:
                    self.state.account_value = eq
                    self.state.available_margin = avail
                    self.state.equity_updated = time.monotonic()
                    self.state.equity_updated_wall = self._now()
            except Exception:
                pass
            cur_prices = _fetch_prices()
            ctx = self._live_eval_context(
                snapshot_time=snapshot_time,
                answer_time=answer_time,
                snapshot_prices=snapshot_prices,
                current_prices=cur_prices,
                tradeable=tradeable,
            )
            decision = check_open_action(
                act,
                mode=ctx.mode,
                now=ctx.now,
                snapshot_time=ctx.snapshot_time,
                answer_time=ctx.answer_time,
                equity=ctx.equity,
                peak_equity=ctx.peak_equity,
                day_start_equity=ctx.day_start_equity,
                drawdown_stopped=ctx.drawdown_stopped,
                drawdown_mode=ctx.drawdown_mode,
                opened_today=ctx.opened_today,
                consecutive_failures=ctx.consecutive_failures,
                allowed_coins=ctx.allowed_coins,
                tradeable_coins=ctx.tradeable_coins,
                unmanaged_coins=ctx.unmanaged_coins,
                closing_coins=ctx.closing_coins,
                open_positions=ctx.positions,
                untracked_notional=ctx.untracked_notional,
                snapshot_prices=ctx.snapshot_prices,
                current_prices=ctx.current_prices,
                touched_coins=touched,
                ai_state_error=ctx.ai_state_error,
            )
            if not decision.accepted:
                results.append(self._record_action_refusal(act, decision.reason or "limit_refused"))
                continue

            ok, exec_err, trade_id = self.callbacks.execute_open(
                act, snapshot_time, answer_time, snapshot_prices, self.prompt_version
            )
            if ok:
                self.ai_state.record_opened_trade(self._now(), trade_id)
                touched.add(act.coin)
                results.append(
                    {
                        "action": asdict(act),
                        "status": "executed",
                        "reason": None,
                        "trade_id": trade_id,
                    }
                )
            else:
                results.append(self._record_action_refusal(act, exec_err or "open_failed"))

        return results

    # ------------------------------------------------------------------
    # Dry-run inspection for `hyperagent ai-check`
    # ------------------------------------------------------------------

    def dry_run_check(
        self,
        *,
        do_call: bool = False,
        refresh_market_data: bool = True,
    ) -> Dict[str, Any]:
        """Build the real input, measure size & max cost, and optionally run ONE dry-run call.

        NEVER trades, NEVER modifies positions or paper account.
        """
        self._assert_paper_mode()
        t_start = time.monotonic()
        snapshot, skip_reason, snapshot_prices = asyncio.run(
            self.build_snapshot(refresh_market_data=refresh_market_data)
        )
        t_built = time.monotonic()
        now = self._now()
        system_prompt = build_system_prompt()
        schema = build_response_schema()

        if snapshot is None:
            return {
                "ok": False,
                "skip_reason": skip_reason,
                "prompt_version": self.prompt_version,
                "model": CLAUDE_MODEL,
                "effort": CLAUDE_EFFORT,
                "max_tokens": CLAUDE_MAX_TOKENS,
                "build_duration_sec": round(t_built - t_start, 2),
            }

        user_message = format_user_message(snapshot)
        est_input_tokens = estimate_input_tokens(system_prompt, user_message, schema)
        worst_case_cost = estimate_worst_case_cost(est_input_tokens, CLAUDE_MAX_TOKENS)
        price_to_ready_sec = max(0.0, self._now() - float(snapshot["built_at"]))
        day_spent, month_spent, unreadable = self.spending.totals(now)
        budget_ok, budget_reason = (
            (False, "spending_file_unreadable")
            if unreadable
            else check_budget(day_spent, month_spent, worst_case_cost)
        )

        report: Dict[str, Any] = {
            "ok": True,
            "prompt_version": self.prompt_version,
            "model": CLAUDE_MODEL,
            "effort": CLAUDE_EFFORT,
            "max_tokens": CLAUDE_MAX_TOKENS,
            "input_chars": len(user_message),
            "input_bytes": len(user_message.encode("utf-8")),
            "system_chars": len(system_prompt),
            "estimated_input_tokens": est_input_tokens,
            "worst_case_cost_usd": worst_case_cost,
            "build_duration_sec": round(t_built - t_start, 2),
            "price_to_ready_sec": round(price_to_ready_sec, 2),
            "spend_today_usd": day_spent,
            "spend_month_usd": month_spent,
            "budget_ok": budget_ok,
            "budget_reason": budget_reason,
            "snapshot": snapshot,
            "user_message": user_message,
            "called": False,
        }

        if not do_call:
            return report

        parsed, meta = self._invoke_claude(snapshot, now=self._now())
        answer_time = self._now()
        report["called"] = bool(meta["called"])
        report["call_meta"] = meta
        report["valid"] = parsed is not None
        report["simulated_decisions"] = []

        if parsed is not None:
            try:
                cur_prices = asyncio.run(self.client.get_exchange_prices())
            except Exception:
                cur_prices = dict(snapshot_prices)
            try:
                tradeable = set(asyncio.run(self.client.tradeable_coins()))
            except Exception:
                tradeable = set(snapshot_prices)
            ctx = self._live_eval_context(
                snapshot_time=float(snapshot["built_at"]),
                answer_time=answer_time,
                snapshot_prices=snapshot_prices,
                current_prices=cur_prices,
                tradeable=tradeable,
            )
            # In dry-run, use consecutive_failures=0 since this answer is valid.
            ctx.consecutive_failures = 0
            decisions: List[ActionDecision] = evaluate_actions(parsed, ctx)
            report["simulated_decisions"] = [
                {
                    "action": asdict(d.action),
                    "accepted": d.accepted,
                    "reason": d.reason,
                    "computed_notional_usd": d.computed_notional_usd,
                    "computed_stop_price": d.computed_stop_price,
                    "computed_target_price": d.computed_target_price,
                }
                for d in decisions
            ]

        if self.recorder is not None and meta["called"]:
            self.recorder.record(
                "ai_call",
                state=self.state,
                strategy=AI_STRATEGY_KEY,
                reason=meta.get("error") or "ai_check_dry_run",
                timestamp=answer_time,
                extra={
                    "prompt_version": self.prompt_version,
                    "model": CLAUDE_MODEL,
                    "effort": CLAUDE_EFFORT,
                    "trigger": "ai_check",
                    "tokens": meta["tokens"],
                    "cost_usd": meta["cost_usd"],
                    "reserved_cost_usd": meta["reserved_cost_usd"],
                    "stop_reason": meta["stop_reason"],
                    "request_id": meta["request_id"],
                    "valid": parsed is not None,
                    "dry_run": True,
                    "input": snapshot,
                    "answer": meta["raw_answer"],
                    "action_results": report["simulated_decisions"],
                },
            )

        return report


def _safe_content_preview(content: Any) -> Any:
    if content is None:
        return None
    if isinstance(content, str):
        return content[:2000]
    if isinstance(content, (list, tuple)):
        out = []
        for b in content[:5]:
            if isinstance(b, dict):
                out.append({k: str(v)[:500] for k, v in b.items()})
            else:
                out.append(
                    {
                        "type": getattr(b, "type", type(b).__name__),
                        "text": str(getattr(b, "text", ""))[:500],
                    }
                )
        return out
    return str(content)[:500]
