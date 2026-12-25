"""Append-only monthly decision records (JSONL) and independent report reconciliation.

One JSON line per event (signal, refusal, order, fill, exit, funding,
limit_change, restart), written beside the state file in monthly files:
  records-<mode>-YYYY-MM.jsonl

Failed writes are logged once and never block exits; entries are refused while
records cannot be written. Private keys are never written.

`generate_report()` recomputes cash balance, realized PnL, fees, funding and
open positions purely from the records, independently of the account file, and
checks whether they agree to the cent.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from hyperagent import config
from hyperagent.core.client import TAKER_FEE_RATE
from hyperagent.core.store import paper_account_path, state_path

logger = logging.getLogger(__name__)

_EPS = 1e-9


def records_dir(state_file: Optional[Path] = None) -> Path:
    base = Path(state_file) if state_file is not None else state_path()
    return base.parent


def monthly_record_path(
    mode: str,
    timestamp: Optional[float] = None,
    state_file: Optional[Path] = None,
) -> Path:
    ym = time.strftime("%Y-%m", time.gmtime(time.time() if timestamp is None else timestamp))
    return records_dir(state_file) / f"records-{mode}-{ym}.jsonl"


def list_record_files(
    mode: str, state_file: Optional[Path] = None
) -> List[Path]:
    folder = records_dir(state_file)
    if not folder.is_dir():
        return []
    return sorted(folder.glob(f"records-{mode}-*.jsonl"))


def _open_positions_snapshot(state: Any) -> List[dict]:
    if state is None:
        return []
    with state._lock:
        return [
            {
                "coin": p.coin,
                "side": p.side,
                "size": float(p.size),
                "entry_price": float(p.entry_price),
                "trade_id": getattr(p, "trade_id", "") or "",
            }
            for p in state.positions
        ]


def _json_default(obj: Any) -> Any:
    if hasattr(obj, "item"):
        return obj.item()
    return str(obj)


class DecisionRecorder:
    """Thread-safe append-only JSONL writer for trading decision records."""

    def __init__(
        self,
        mode: Optional[str] = None,
        state_file: Optional[Path] = None,
        on_error: Optional[Callable[[str], None]] = None,
        fsync: bool = True,
    ):
        self.mode = mode or config.MODE
        self.state_file = Path(state_file) if state_file is not None else None
        self._on_error = on_error
        self._fsync = fsync
        self._lock = threading.Lock()
        self.write_failed: bool = False
        self._failure_logged: bool = False
        self._recorded_fills: Set[str] = set()
        self._recorded_funding: Set[str] = set()

    def _path_for(self, ts: float) -> Path:
        return monthly_record_path(self.mode, ts, self.state_file)

    def _append_line(self, path: Path, line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(path), flags, 0o600)
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                if self._fsync:
                    os.fsync(f.fileno())
        except BaseException:
            raise

    def record(
        self,
        event: str,
        *,
        state: Any = None,
        coin: Optional[str] = None,
        strategy: Optional[str] = None,
        direction: Optional[str] = None,
        score: Optional[float] = None,
        reason: Optional[str] = None,
        prices: Optional[Dict[str, float]] = None,
        spread: Optional[float] = None,
        funding: Optional[float] = None,
        equity: Optional[float] = None,
        open_positions: Optional[List[dict]] = None,
        trade_id: Optional[str] = None,
        timestamp: Optional[float] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Append one record. Never raises; logs once per outage."""
        ts = time.time() if timestamp is None else float(timestamp)
        if equity is None and state is not None:
            eq = getattr(state, "account_value", 0.0)
            equity = float(eq) if eq else None
        if open_positions is None and state is not None:
            open_positions = _open_positions_snapshot(state)
        if funding is None and state is not None and coin:
            rate = getattr(state, "funding_rates", {}).get(coin)
            if rate is not None:
                funding = float(rate)
        if prices is None and state is not None:
            if coin and coin in getattr(state, "prices", {}):
                prices = {coin: float(state.prices[coin])}
            else:
                prices = {}

        entry: Dict[str, Any] = {
            "time": ts,
            "iso_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "mode": self.mode,
            "event": event,
            "coin": coin,
            "strategy": strategy,
            "direction": direction,
            "score": float(score) if score is not None else None,
            "reason": reason,
            "prices": prices or {},
            "spread": float(spread) if spread is not None else None,
            "funding": float(funding) if funding is not None else None,
            "equity": float(equity) if equity is not None else None,
            "open_positions": open_positions if open_positions is not None else [],
            "trade_id": trade_id or "",
        }
        if extra:
            for k, v in extra.items():
                # Never allow key material to slip into decision records.
                kl = k.lower()
                if (
                    "private_key" in kl
                    or "secret" in kl
                    or "api_key" in kl
                    or "auth_token" in kl
                ):
                    continue
                entry[k] = v

        line = json.dumps(entry, default=_json_default, separators=(",", ":"))
        # Defense in depth: never let configured private or API keys hit disk.
        for secret_val in (
            getattr(config, "HL_AGENT_PRIVATE_KEY", ""),
            getattr(config, "HYPERAGENT_ANTHROPIC_API_KEY", ""),
            os.environ.get("HYPERAGENT_ANTHROPIC_API_KEY", ""),
        ):
            if secret_val and len(secret_val) >= 8 and secret_val in line:
                line = line.replace(secret_val, "[REDACTED]")
        with self._lock:
            try:
                self._append_line(self._path_for(ts), line)
            except OSError as exc:
                self.write_failed = True
                if not self._failure_logged:
                    self._failure_logged = True
                    msg = f"[RECORDS] ERROR: could not write decision record, entries blocked: {exc}"
                    logger.error(msg)
                    if self._on_error is not None:
                        try:
                            self._on_error(msg)
                        except Exception:
                            pass
                return False
            self.write_failed = False
            self._failure_logged = False
            return True

    def record_fill_once(
        self,
        fill_id: str,
        *,
        coin: str,
        side: str,
        size: float,
        price: float,
        fee: float,
        closed_pnl: float = 0.0,
        liquidation_penalty: float = 0.0,
        is_entry: bool = False,
        order_id: Optional[str] = None,
        trade_id: str = "",
        strategy: Optional[str] = None,
        direction: Optional[str] = None,
        reason: Optional[str] = None,
        spread: Optional[float] = None,
        state: Any = None,
        timestamp: Optional[float] = None,
    ) -> bool:
        """Record a fill at most once per process by fill_id."""
        with self._lock:
            if fill_id in self._recorded_fills:
                return not self.write_failed
        ok = self.record(
            "fill",
            state=state,
            coin=coin,
            strategy=strategy,
            direction=direction,
            reason=reason,
            prices={coin: float(price)},
            spread=spread,
            trade_id=trade_id,
            timestamp=timestamp,
            extra={
                "fill_id": str(fill_id),
                "order_id": str(order_id) if order_id is not None else None,
                "side": side,
                "size": float(size),
                "price": float(price),
                "fee": float(fee),
                "closed_pnl": float(closed_pnl),
                "liquidation_penalty": float(liquidation_penalty),
                "is_entry": bool(is_entry),
            },
        )
        if ok:
            with self._lock:
                self._recorded_fills.add(fill_id)
        return ok

    def record_funding_once(
        self,
        funding_id: str,
        *,
        coin: str,
        usdc: float,
        funding_rate: float,
        price: float = 0.0,
        size: float = 0.0,
        state: Any = None,
        timestamp: Optional[float] = None,
    ) -> bool:
        """Record a funding payment at most once per process by funding_id."""
        with self._lock:
            if funding_id in self._recorded_funding:
                return not self.write_failed
        ok = self.record(
            "funding",
            state=state,
            coin=coin,
            funding=float(funding_rate),
            prices={coin: float(price)} if price > 0 else {},
            timestamp=timestamp,
            extra={
                "funding_id": str(funding_id),
                "funding_usdc": float(usdc),
                "funding_rate": float(funding_rate),
                "position_size": float(size),
            },
        )
        if ok:
            with self._lock:
                self._recorded_funding.add(funding_id)
        return ok

    def record_funding_missing_once(
        self,
        funding_id: str,
        *,
        coin: str,
        hour_ms: int,
        reason: str,
        price: float = 0.0,
        size: float = 0.0,
        state: Any = None,
        timestamp: Optional[float] = None,
    ) -> bool:
        """Record an abandoned funding hour at most once per process."""
        key = f"missing:{funding_id}"
        with self._lock:
            if key in self._recorded_funding:
                return not self.write_failed
        ok = self.record(
            "funding_missing",
            state=state,
            coin=coin,
            reason=reason,
            prices={coin: float(price)} if price > 0 else {},
            timestamp=timestamp,
            extra={
                "funding_id": str(funding_id),
                "hour_ms": int(hour_ms),
                "position_size": float(size),
                "funding_usdc": 0.0,
            },
        )
        if ok:
            with self._lock:
                self._recorded_funding.add(key)
        return ok

    def seed_seen_from_disk(self) -> None:
        """Load already-recorded fill_ids and funding_ids from disk to prevent
        duplicate emissions across restarts."""
        for path in list_record_files(self.mode, self.state_file):
            try:
                with path.open("r", encoding="utf-8") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            rec = json.loads(raw)
                        except ValueError:
                            continue
                        if rec.get("event") == "fill" and rec.get("fill_id"):
                            self._recorded_fills.add(str(rec["fill_id"]))
                        elif rec.get("event") == "funding" and rec.get("funding_id"):
                            self._recorded_funding.add(str(rec["funding_id"]))
                        elif rec.get("event") == "funding_missing" and rec.get("funding_id"):
                            self._recorded_funding.add(f"missing:{rec['funding_id']}")
            except OSError:
                continue


# ---------------------------------------------------------------------------
# Independent report generation (`hyperagent report`)
# ---------------------------------------------------------------------------


@dataclass
class ReportResult:
    mode: str
    files_read: int = 0
    total_records: int = 0
    malformed_lines: int = 0
    event_counts: Dict[str, int] = field(default_factory=dict)
    refusals: Dict[str, int] = field(default_factory=dict)
    starting_balance: float = 0.0
    realized_gross_pnl: float = 0.0
    total_fees: float = 0.0
    total_funding: float = 0.0
    total_liquidation_penalty: float = 0.0
    recomputed_cash: float = 0.0
    recomputed_unrealized: float = 0.0
    recomputed_equity: float = 0.0
    recomputed_positions: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    closed_exits: int = 0
    winning_exits: int = 0
    account_file_found: bool = False
    account_cash: Optional[float] = None
    account_equity: Optional[float] = None
    account_positions: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    cash_diff: Optional[float] = None
    equity_diff: Optional[float] = None
    positions_match: Optional[bool] = None
    agrees_to_cent: Optional[bool] = None
    # AI trader metrics (always kept separate from trading account balance)
    ai_calls: int = 0
    ai_valid_calls: int = 0
    ai_failed_calls: int = 0
    ai_input_tokens: int = 0
    ai_output_tokens: int = 0
    ai_cache_creation_tokens: int = 0
    ai_cache_read_tokens: int = 0
    ai_total_cost_usd: float = 0.0
    ai_prompt_versions: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def generate_report(
    state_file: Optional[Path] = None,
    mode: Optional[str] = None,
    account_file: Optional[Path] = None,
) -> ReportResult:
    """Recompute balance and trading result from JSONL records alone and
    compare to the account file (paper) or state file (testnet)."""
    mode = mode or config.MODE
    files = list_record_files(mode, state_file)
    report = ReportResult(mode=mode, files_read=len(files))

    events: List[dict] = []
    counts: Counter = Counter()
    refusals: Counter = Counter()

    for path in files:
        try:
            with path.open("r", encoding="utf-8") as f:
                for line_no, raw in enumerate(f, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        report.malformed_lines += 1
                        continue
                    if not isinstance(rec, dict):
                        report.malformed_lines += 1
                        continue
                    events.append(rec)
        except OSError as exc:
            report.notes.append(f"Could not read {path.name}: {exc}")

    report.total_records = len(events)

    # Sort deterministically by timestamp, keeping file order for ties.
    events.sort(key=lambda r: float(r.get("time", 0.0)))

    starting_balance: Optional[float] = None
    seen_fills: Set[str] = set()
    seen_funding: Set[str] = set()
    seen_adjustments: Set[str] = set()
    # coin -> [szi, entry_px, accumulated_open_entry_fees]
    sim_positions: Dict[str, List[float]] = {}
    last_prices: Dict[str, float] = {}
    gross_pnl = 0.0
    total_fees = 0.0
    closed_trade_fees = 0.0
    total_funding = 0.0
    total_liq_penalty = 0.0
    exit_pnls: Dict[str, float] = {}
    first_record_time: Optional[float] = (
        float(events[0].get("time", 0.0)) if events else None
    )
    seeded_initial_positions = False
    seeded_count = 0

    for rec in events:
        ev = str(rec.get("event") or "")
        counts[ev] += 1

        # Track latest prices seen in records for open-position valuation fallback.
        for c, px in (rec.get("prices") or {}).items():
            try:
                val = float(px)
                if val > 0:
                    last_prices[c] = val
            except (TypeError, ValueError):
                pass

        if ev == "restart":
            sb = rec.get("starting_balance")
            if starting_balance is None and sb is not None:
                try:
                    starting_balance = float(sb)
                except (TypeError, ValueError):
                    pass
            # On testnet, the first restart record carries any positions that
            # were already open before decision recording began. Seed them so
            # subsequent closes compute realized PnL & entry fee accurately.
            if (
                mode == "testnet"
                and not seeded_initial_positions
                and not seen_fills
            ):
                seeded_initial_positions = True
                for p in rec.get("open_positions") or []:
                    try:
                        c = str(p.get("coin") or "")
                        sz = float(p.get("size") or 0.0)
                        epx = float(p.get("entry_price") or 0.0)
                        side = str(p.get("side") or "").lower()
                        if c and sz > _EPS and epx > 0 and side in ("long", "short"):
                            szi = sz if side == "long" else -sz
                            est_entry_fee = sz * epx * TAKER_FEE_RATE
                            sim_positions[c] = [szi, epx, est_entry_fee]
                            seeded_count += 1
                    except (TypeError, ValueError):
                        pass

        elif ev == "refusal":
            reason = str(rec.get("reason") or "unknown")
            refusals[reason] += 1

        elif ev == "fill":
            fid = str(rec.get("fill_id") or "")
            if fid:
                if fid in seen_fills:
                    continue
                seen_fills.add(fid)
            coin = str(rec.get("coin") or "")
            side = str(rec.get("side") or "").lower()
            size = float(rec.get("size") or 0.0)
            price = float(rec.get("price") or 0.0)
            fee = float(rec.get("fee") or 0.0)
            liq_pen = float(rec.get("liquidation_penalty") or 0.0)
            if not coin or size <= 0 or price <= 0:
                continue
            last_prices[coin] = price

            is_buy = side in ("buy", "b", "long")
            signed = size if is_buy else -size
            start_szi, entry_px, open_fee = sim_positions.get(coin, [0.0, 0.0, 0.0])
            end_szi = round(start_szi + signed, 8)
            closed = min(size, abs(start_szi)) if start_szi * signed < 0 else 0.0
            realized = 0.0
            if closed > 0:
                realized = (price - entry_px) * closed * (1.0 if start_szi > 0 else -1.0)
                closed_entry_fee = open_fee * (closed / abs(start_szi))
                closed_exit_fee = fee * (closed / size)
                closed_trade_fees += closed_entry_fee + closed_exit_fee
                rem_open_fee = open_fee - closed_entry_fee
                new_open_fee = fee - closed_exit_fee
            else:
                rem_open_fee = open_fee + fee
                new_open_fee = 0.0

            if abs(end_szi) <= _EPS:
                sim_positions.pop(coin, None)
            elif closed == 0:
                new_entry = (abs(start_szi) * entry_px + size * price) / abs(end_szi)
                sim_positions[coin] = [end_szi, new_entry, rem_open_fee]
            elif start_szi * end_szi < 0:
                sim_positions[coin] = [end_szi, price, new_open_fee]
            else:
                sim_positions[coin] = [end_szi, entry_px, rem_open_fee]

            gross_pnl += realized
            total_fees += fee
            total_liq_penalty += liq_pen

        elif ev == "fee_adjustment":
            aid = str(rec.get("adjustment_id") or "")
            if aid:
                if aid in seen_adjustments:
                    continue
                seen_adjustments.add(aid)
            delta = float(rec.get("fee_delta") or 0.0)
            total_fees += delta
            closed_trade_fees += delta

        elif ev == "funding":
            fid = str(rec.get("funding_id") or "")
            if fid:
                if fid in seen_funding:
                    continue
                seen_funding.add(fid)
            total_funding += float(rec.get("funding_usdc") or 0.0)

        elif ev == "exit":
            report.closed_exits += 1
            pnl = rec.get("pnl")
            if pnl is not None and float(pnl) > 0:
                report.winning_exits += 1
            tid = str(rec.get("trade_id") or "")
            if tid and pnl is not None:
                exit_pnls[tid] = exit_pnls.get(tid, 0.0) + float(pnl)

        elif ev == "ai_call":
            report.ai_calls += 1
            if rec.get("valid"):
                report.ai_valid_calls += 1
            else:
                report.ai_failed_calls += 1
            try:
                report.ai_total_cost_usd += float(rec.get("cost_usd") or 0.0)
            except (TypeError, ValueError):
                pass
            toks = rec.get("tokens") or {}
            if isinstance(toks, dict):
                report.ai_input_tokens += int(toks.get("input_tokens") or 0)
                report.ai_output_tokens += int(toks.get("output_tokens") or 0)
                report.ai_cache_creation_tokens += int(toks.get("cache_creation_input_tokens") or 0)
                report.ai_cache_read_tokens += int(toks.get("cache_read_input_tokens") or 0)
            pv = str(rec.get("prompt_version") or "")
            if pv and pv not in report.ai_prompt_versions:
                report.ai_prompt_versions.append(pv)

    if starting_balance is None:
        starting_balance = float(config.PAPER_BALANCE) if mode == "paper" else 0.0
        if mode == "paper" and report.total_records > 0:
            report.notes.append(
                "No restart record with starting_balance found; fell back to HYPERAGENT_PAPER_BALANCE."
            )

    recomputed_cash = (
        starting_balance + gross_pnl - total_fees + total_funding - total_liq_penalty
    )

    report.event_counts = dict(counts)
    report.refusals = dict(refusals)
    report.starting_balance = starting_balance
    report.realized_gross_pnl = gross_pnl
    report.total_fees = total_fees
    report.total_funding = total_funding
    report.total_liquidation_penalty = total_liq_penalty
    report.recomputed_cash = recomputed_cash
    report.recomputed_positions = {
        c: (szi, entry) for c, (szi, entry, _fee) in sim_positions.items()
    }
    open_entry_fees = sum(open_fee for _szi, _entry, open_fee in sim_positions.values())

    # Compare independently against the account file (paper mode)
    if mode == "paper":
        acct_path = Path(account_file) if account_file is not None else paper_account_path(state_file)
        if acct_path.is_file():
            try:
                acct = json.loads(acct_path.read_text(encoding="utf-8"))
                report.account_file_found = True
                acct_cash = float(acct.get("cash", 0.0))
                report.account_cash = acct_cash
                mark_prices = {
                    c: float(px) for c, px in (acct.get("last_mark_prices") or {}).items()
                }
                acct_positions: Dict[str, Tuple[float, float]] = {}
                acct_unrealized = 0.0
                for c, p in (acct.get("positions") or {}).items():
                    szi = float(p.get("szi", 0.0))
                    entry_px = float(p.get("entry_px", 0.0))
                    if abs(szi) > _EPS:
                        acct_positions[c] = (szi, entry_px)
                        mpx = mark_prices.get(c, last_prices.get(c, entry_px))
                        acct_unrealized += (mpx - entry_px) * szi
                report.account_positions = acct_positions
                report.account_equity = acct_cash + acct_unrealized

                # Value recomputed open positions at the same mark prices for an apples-to-apples equity check.
                rec_unrealized = 0.0
                for c, (szi, entry_px) in report.recomputed_positions.items():
                    mpx = mark_prices.get(c, last_prices.get(c, entry_px))
                    rec_unrealized += (mpx - entry_px) * szi
                report.recomputed_unrealized = rec_unrealized
                report.recomputed_equity = recomputed_cash + rec_unrealized

                pos_ok = set(report.recomputed_positions) == set(acct_positions) and all(
                    abs(report.recomputed_positions[c][0] - acct_positions[c][0]) <= 1e-6
                    and abs(report.recomputed_positions[c][1] - acct_positions[c][1]) <= 1e-4
                    for c in acct_positions
                )
                report.positions_match = pos_ok
                report.cash_diff = recomputed_cash - acct_cash
                report.equity_diff = report.recomputed_equity - report.account_equity
                report.agrees_to_cent = (
                    abs(report.cash_diff) < 0.01
                    and abs(report.equity_diff) < 0.01
                    and pos_ok
                )
            except (OSError, ValueError, KeyError, TypeError) as exc:
                report.notes.append(f"Could not read paper account file {acct_path}: {exc}")
        else:
            report.notes.append(f"Paper account file not found at {acct_path}.")
            rec_unrealized = sum(
                (last_prices.get(c, entry) - entry) * szi
                for c, (szi, entry) in report.recomputed_positions.items()
            )
            report.recomputed_unrealized = rec_unrealized
            report.recomputed_equity = recomputed_cash + rec_unrealized
    else:
        rec_unrealized = sum(
            (last_prices.get(c, entry) - entry) * szi
            for c, (szi, entry) in report.recomputed_positions.items()
        )
        report.recomputed_unrealized = rec_unrealized
        report.recomputed_equity = recomputed_cash + rec_unrealized
        # In testnet mode, compare like with like: closed trades recorded since
        # the first decision record vs closed trades in state-testnet.json over
        # the same window. Open position entry fees and pre-record history are
        # excluded and noted explicitly.
        sf = Path(state_file) if state_file is not None else state_path()
        if sf.is_file() and first_record_time is not None:
            try:
                st = json.loads(sf.read_text(encoding="utf-8"))
                comparable = []
                excluded_older = 0
                for t in st.get("trade_history", []):
                    ex_t = t.get("exit_time")
                    if ex_t is None or float(ex_t) < first_record_time - 1.0:
                        excluded_older += 1
                    else:
                        comparable.append(t)
                state_realized = sum(float(t.get("pnl", 0.0)) for t in comparable)
                closed_from_records = (
                    gross_pnl - closed_trade_fees + total_funding - total_liq_penalty
                )
                report.account_file_found = True
                report.account_cash = state_realized
                report.cash_diff = closed_from_records - state_realized
                report.agrees_to_cent = abs(report.cash_diff) < 0.01
                if excluded_older:
                    report.notes.append(
                        f"Excluded {excluded_older} state trade(s) predating the first "
                        "decision record from comparison."
                    )
                if seeded_count:
                    report.notes.append(
                        f"Seeded {seeded_count} pre-record open position(s) from the first "
                        "restart record (entry fee estimated at base taker rate)."
                    )
                if open_entry_fees > 0:
                    report.notes.append(
                        f"Excluded ${open_entry_fees:.4f} in open-position entry fee(s) "
                        "from closed-trade comparison (not yet in state trade_history)."
                    )
                report.notes.append(
                    "Testnet has no local account file; comparison covers closed trades "
                    "since the first record only (live exchange balance not checked)."
                )
            except (OSError, ValueError, KeyError, TypeError) as exc:
                report.notes.append(f"Could not read state file {sf}: {exc}")
        elif sf.is_file():
            report.notes.append("No testnet decision records found to compare against state.")

    return report


def format_report(report: ReportResult) -> str:
    """Format a ReportResult as a concise human-readable report."""
    net_realized = (
        report.realized_gross_pnl
        - report.total_fees
        + report.total_funding
        - report.total_liquidation_penalty
    )
    lines = [
        f"HyperAgent Decision Report ({report.mode.upper()})",
        f"Files read: {report.files_read} | Records: {report.total_records}"
        + (f" | Malformed lines: {report.malformed_lines}" if report.malformed_lines else ""),
    ]
    if report.event_counts:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(report.event_counts.items()))
        lines.append(f"Events: {summary}")
    if report.refusals:
        ref = ", ".join(f"{k}={v}" for k, v in sorted(report.refusals.items(), key=lambda x: -x[1]))
        lines.append(f"Refusals: {ref}")

    lines.append("")
    lines.append("Recomputed from records alone:")
    if report.mode == "paper":
        lines.append(f"  Starting balance:    ${report.starting_balance:,.2f}")
    lines.append(f"  Gross realized PnL:  ${report.realized_gross_pnl:+,.4f}")
    lines.append(f"  Fees paid:          -${report.total_fees:,.4f}")
    lines.append(f"  Funding net:         ${report.total_funding:+,.4f}")
    if report.total_liquidation_penalty:
        lines.append(f"  Liquidation cost:   -${report.total_liquidation_penalty:,.4f}")
    lines.append(f"  Net realized result: ${net_realized:+,.4f}")
    if report.mode == "paper":
        lines.append(f"  Recomputed cash:     ${report.recomputed_cash:,.2f}")
        lines.append(f"  Unrealized PnL:      ${report.recomputed_unrealized:+,.2f}")
        lines.append(f"  Recomputed equity:   ${report.recomputed_equity:,.2f}")
    lines.append(
        f"  Open positions:      {len(report.recomputed_positions)}"
        + (
            " (" + ", ".join(
                f"{c} {szi:+g} @ ${px:,.4g}"
                for c, (szi, px) in sorted(report.recomputed_positions.items())
            ) + ")"
            if report.recomputed_positions
            else ""
        )
    )
    if report.closed_exits:
        wr = (report.winning_exits / report.closed_exits) * 100.0
        lines.append(f"  Exits: {report.closed_exits} (wins: {report.winning_exits}, {wr:.1f}%)")

    if report.ai_calls > 0:
        lines.append("")
        lines.append("AI Trader API usage (separate from trading account):")
        lines.append(
            f"  AI calls:            {report.ai_calls} "
            f"(valid: {report.ai_valid_calls}, failed/invalid: {report.ai_failed_calls})"
        )
        lines.append(
            f"  Tokens:              in={report.ai_input_tokens:,} "
            f"out={report.ai_output_tokens:,} "
            f"cache_write={report.ai_cache_creation_tokens:,} "
            f"cache_read={report.ai_cache_read_tokens:,}"
        )
        lines.append(f"  AI API cost:         ${report.ai_total_cost_usd:,.4f} (never mixed into balance)")
        if report.ai_prompt_versions:
            lines.append(f"  Prompt versions:     {', '.join(report.ai_prompt_versions)}")

    lines.append("")
    if report.mode == "paper" and report.account_file_found:
        lines.append("Comparison with paper account file:")
        lines.append(f"  Account cash:        ${report.account_cash:,.2f} (diff: ${report.cash_diff:+,.4f})")
        lines.append(f"  Account equity:      ${report.account_equity:,.2f} (diff: ${report.equity_diff:+,.4f})")
        lines.append(f"  Positions match:     {'YES' if report.positions_match else 'NO'}")
        lines.append(f"  Agrees to the cent:  {'YES' if report.agrees_to_cent else 'NO'}")
    elif report.mode == "testnet" and report.account_file_found:
        lines.append("Comparison with testnet state file:")
        lines.append(f"  State realized PnL:  ${report.account_cash:+,.4f} (diff: ${report.cash_diff:+,.4f})")
        lines.append(f"  Agrees to the cent:  {'YES' if report.agrees_to_cent else 'NO'}")
    else:
        lines.append("Account file comparison: unavailable")

    for note in report.notes:
        lines.append(f"Note: {note}")
    return "\n".join(lines)
