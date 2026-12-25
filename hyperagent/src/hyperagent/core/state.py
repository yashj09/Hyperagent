"""
Shared state dataclass used by all HyperAgent modules.
Central data store that Textual widgets read from.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple, Deque
from collections import deque
import threading
import time


@dataclass
class Signal:
    coin: str
    direction: str  # "LONG" or "SHORT"
    strategy: str
    score: float  # 0-100
    confidence: str  # "HIGH", "MEDIUM", "LOW"
    reason: str
    timestamp: float = field(default_factory=time.time)
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    trailing_stop_pct: Optional[float] = None
    position_size_usd: Optional[float] = None
    hedge_coin: Optional[str] = None
    hedge_direction: Optional[str] = None
    # Hedge notional per 1 USD of the primary leg (log-price regression slope).
    hedge_ratio: Optional[float] = None
    # pair_id: shared identifier for multi-leg trades (pairs reversion).
    # When both legs carry the same pair_id, risk.py closes both atomically
    # when either one trips its trailing stop — prevents one leg exiting
    # and leaving the other naked-directional.
    pair_id: Optional[str] = None
    # Open-time (ms) of the closed candle this signal came from. One bar may
    # open at most one trade per coin; None for non-candle strategies.
    bar_ts: Optional[int] = None
    # AI trader position context (empty/0 for classic strategies).
    plan: str = ""
    max_hold_seconds: float = 0.0
    prompt_version: str = ""


@dataclass
class TradeRecord:
    coin: str
    side: str
    strategy: str
    entry_price: float
    exit_price: float
    size: float
    pnl: float
    signal: Signal
    entry_time: float
    exit_time: float
    fees: float = 0.0       # round-trip fees in USD; already deducted from pnl
    exit_reason: str = ""   # e.g. "trailing_stop", "take_profit", "exchange"
    # Which exchange fills this record accounts for, so none is booked twice:
    # all fills of our own closing order, or these (fill id -> size).
    order_id: Optional[str] = None
    fills: Dict[str, float] = field(default_factory=dict)
    # What is still an estimate until the next syncs look it up: "fee", "funding"
    # or "fills" (nothing proves this close yet).
    unsettled: List[str] = field(default_factory=list)
    trade_id: str = ""      # links entry records to exit records
    plan: str = ""          # AI trader entry plan linked to this trade


@dataclass
class ActivePosition:
    coin: str
    side: str  # "long" or "short"
    entry_price: float
    current_price: float
    size: float
    stop_loss_price: float
    take_profit_price: float
    trailing_stop_price: float
    high_water_mark: float
    signal: Signal
    entry_time: float
    unrealized_pnl: float = 0.0
    # Echoed from signal.pair_id on open. None for standalone positions.
    pair_id: Optional[str] = None
    trade_id: str = ""      # links entry records to exit records
    plan: str = ""          # AI trader plan for this open position
    max_hold_seconds: float = 0.0  # enforced in code independently of AI


@dataclass
class PendingEntry:
    """An entry order whose outcome is not known yet.

    Saved to disk before the order is sent, so that a lost reply or a killed
    process cannot leave a live position nobody manages.
    """

    signal: Signal
    cloid: str
    size: float
    is_hedge: bool
    created_at: float
    trade_id: str = ""


@dataclass
class RejectedSignal:
    """Records a signal that was rejected before execution. Used for analysis."""

    signal: Signal
    reason: str  # "cooldown", "correlation", "daily_loss", "exposure", "net_directional", "duplicate_coin"
    timestamp: float = field(default_factory=time.time)


@dataclass
class TickDiagnostics:
    """Per-tick progress record emitted by every strategy.

    The strategy mutates this like an accumulator as it walks its coin
    universe. The worker stores the final snapshot on state.last_tick
    after each generate_signal() call so the UI can show users WHY no
    signal fired (or which coin won, with its score).

    `gate_rejections`: bucket counts keyed by a short stable code.
      Strategies pick their own codes — e.g. trend_follower uses
      "regime", "adx_low", "pullback_too_far", "funding_wrong_side".
    `top_candidate`: the best coin+score seen even if below the
      threshold, so the user sees "closest miss" instead of silence.
    """

    strategy: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    coins_evaluated: int = 0
    coins_skipped_no_data: int = 0
    gate_rejections: Dict[str, int] = field(default_factory=dict)
    top_candidate_coin: Optional[str] = None
    top_candidate_score: float = 0.0
    top_candidate_detail: str = ""
    signal_fired: bool = False
    signal_coin: Optional[str] = None
    signal_direction: Optional[str] = None
    signal_score: float = 0.0
    # Optional human-readable "why nothing fired" — only set when the
    # strategy explicitly blocked itself (e.g. funding waiting for
    # settlement window).
    blocker: Optional[str] = None

    def reject(self, gate: str, count: int = 1) -> None:
        """Record a gate rejection by code."""
        self.gate_rejections[gate] = self.gate_rejections.get(gate, 0) + count

    def note_candidate(self, coin: str, score: float, detail: str = "") -> None:
        """Track the best candidate seen so far, even below threshold."""
        if score > self.top_candidate_score:
            self.top_candidate_coin = coin
            self.top_candidate_score = score
            self.top_candidate_detail = detail

    def summary(self) -> str:
        """One-line text summary for the log. Compact on purpose."""
        if self.blocker:
            # [waiting] prefix makes it clear to users this isn't an error —
            # the strategy is intentionally idle until the named condition.
            return f"[waiting] {self.blocker}"
        if self.signal_fired:
            return (
                f"SIGNAL {self.signal_direction} {self.signal_coin} "
                f"score={self.signal_score:.0f}"
            )
        gates = ", ".join(
            f"{k}={v}" for k, v in sorted(self.gate_rejections.items())
        )
        top = ""
        if self.top_candidate_coin:
            top = (
                f" | closest: {self.top_candidate_coin} "
                f"{self.top_candidate_detail}"
            )
        return (
            f"no signal | evaluated={self.coins_evaluated}{top}"
            + (f" | {gates}" if gates else "")
        )

    @property
    def elapsed_ms(self) -> int:
        if self.finished_at <= 0 or self.started_at <= 0:
            return 0
        return int((self.finished_at - self.started_at) * 1000)


@dataclass
class AgentState:
    # Market data
    prices: Dict[str, float] = field(default_factory=dict)
    funding_rates: Dict[str, float] = field(default_factory=dict)
    open_interest: Dict[str, float] = field(default_factory=dict)
    funding_updated: float = 0.0  # wall time funding_rates was last refreshed

    # Strategy
    active_strategy: str = "momentum"

    # Trading
    positions: list = field(default_factory=list)  # List[ActivePosition]
    trade_history: list = field(default_factory=list)  # List[TradeRecord]
    daily_pnl: float = 0.0
    daily_date: str = ""  # UTC YYYY-MM-DD that daily_pnl belongs to
    total_trades: int = 0
    winning_trades: int = 0

    # Account
    account_value: float = 0.0
    available_margin: float = 0.0
    equity_updated: float = 0.0  # monotonic timestamp of last fresh equity read
    equity_updated_wall: float = 0.0  # wall-clock timestamp of last fresh equity read
    prices_updated_wall: float = 0.0  # wall-clock timestamp of last fresh price read
    mode: str = "testnet"
    paper_starting_balance: float = 0.0

    # AI trader live dashboard snapshot (atomically replaced by AI worker)
    ai_status: Optional[Dict[str, object]] = None

    # Peak drawdown limits (both modes; persisted)
    peak_equity: float = 0.0
    drawdown_stopped: bool = False
    drawdown_stopped_at: float = 0.0
    drawdown_mode: str = "normal"  # "normal", "reduce_only", "stopped"

    # Regime & analytics
    regime: Dict[str, str] = field(default_factory=dict)
    atr: Dict[str, float] = field(default_factory=dict)
    last_trade_time: Dict[str, float] = field(default_factory=dict)

    # Liquidation cascade v2 stats (per coin); empty until a source is wired up
    # Values are CoinLiquidationStats objects (imported lazily to avoid cycle)
    liquidation_stats: Dict[str, object] = field(default_factory=dict)
    liquidation_stats_updated: float = 0.0

    # Rejected-signal audit trail (for post-mortem analysis)
    rejected_signals: Deque = field(default_factory=lambda: deque(maxlen=200))

    # Equity curve snapshots: (timestamp_seconds, equity_usd) samples
    # appended by run_equity_tracker worker (1/min). maxlen=2880 = 48h
    # at 1-min resolution. Read by Analytics tab equity chart.
    equity_history: Deque[Tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=2880)
    )

    # Coins that user chose to ignore at startup reconciliation — the HL
    # position is left alone and strategies skip trading the coin until
    # restart. Populated by the reconciliation modal, read in run_strategy.
    reconciliation_ignored: Set[str] = field(default_factory=set)

    # Coins with an exchange position we are not managing. Entries are refused:
    # Hyperliquid nets per coin, so trading them would corrupt both positions.
    untracked_coins: Set[str] = field(default_factory=set)

    # USD value of those positions. They share our margin, so they count
    # towards the exposure cap.
    untracked_notional: float = 0.0

    # Entry orders sent (or about to be) whose outcome is unknown. No other
    # entry may start while there is one.
    pending_entries: List[PendingEntry] = field(default_factory=list)

    # Coins strategies must skip in the current tick: not listed on the trading
    # network, or already refused by a gate. Lets the next-best coin through.
    skip_coins: Set[str] = field(default_factory=set)

    # Coins with a close order in flight, so the stop monitor, kill switch and
    # strategy exits cannot close (and record) the same position twice.
    closing: Set[str] = field(default_factory=set)

    # Wall time of the last kill switch. Entries on older signals must not open.
    killed_at: float = 0.0

    # Set by the stop monitor, consumed by the UI. Workers must never wait for
    # the UI thread: a stalled terminal would stall the stops.
    flash_stop_loss: bool = False

    # Status
    is_running: bool = False
    status_message: str = "Idle"

    # Latest completed strategy tick — the UI reads this to show the user
    # what the strategy worker is actually doing. Overwritten atomically
    # by the worker (pointer-swap of a new TickDiagnostics dataclass), so
    # readers get a consistent snapshot without holding a lock.
    last_tick: Optional[TickDiagnostics] = None
    # Wall-clock time of the most recent tick completion. The dashboard
    # renders "last tick Ns ago" off this so users instantly see if the
    # strategy worker has stalled.
    last_tick_time: float = 0.0

    # Coaching surface — populated by the strategy worker whenever the
    # strategy has been silent past the suggestion threshold. Three UI
    # surfaces read these: the Dashboard Tick row (inline), the tab label
    # (badge), and the Strategy screen's panel. Keeping them on state
    # means all three render consistently from one source of truth.
    #
    # Stored as raw Suggestion objects (not formatted strings) so each
    # renderer can pick its own format (compact vs. full). Empty list =
    # no coaching needed (strategy firing, or silent < threshold).
    active_suggestions: list = field(default_factory=list)
    # "Try strategy X" hints, already rendered to string. Only populated
    # after SUGGESTIONS_STALE_TICKS_STRONG ticks silent.
    active_alternatives: List[str] = field(default_factory=list)
    # Number of consecutive silent ticks the strategy worker has logged.
    # Surfaces read this to show "silent Nm" countdowns.
    silent_tick_count: int = 0

    # Log
    log_lines: Deque = field(default_factory=lambda: deque(maxlen=100))
    # Lines ever logged. The deque drops old lines, so readers must track their
    # position against this counter, not against len(log_lines).
    log_total: int = 0

    # Re-entrant lock for thread-safe mutation of positions, trade_history,
    # daily_pnl, rejected_signals, last_trade_time. Re-entrant so the same
    # thread can acquire it multiple times (e.g. risk.check_trailing_stops
    # already holds the lock when it calls internal helpers).
    # IMPORTANT: Dataclass cannot default to threading.RLock() because deepcopy
    # would break — use default_factory.
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def add_log(self, message: str):
        timestamp = time.strftime("%H:%M:%S")
        with self._lock:
            self.log_lines.append(f"[{timestamp}] {message}")
            self.log_total += 1

    def add_rejected_signal(self, signal: "Signal", reason: str) -> None:
        """Record a rejected signal for analysis."""
        with self._lock:
            self.rejected_signals.append(RejectedSignal(signal=signal, reason=reason))

    @property
    def win_rate(self) -> float:
        if self.total_trades == 0:
            return 0.0
        return (self.winning_trades / self.total_trades) * 100
