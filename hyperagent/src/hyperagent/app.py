"""
HyperAgent — Autonomous Trading Terminal for Hyperliquid.

Main Textual application entry point. Composes the dashboard, strategy
configuration, and trade journal screens inside a tabbed layout and runs
background workers for price feeds, scanning, strategy execution, and
stop-loss monitoring.
"""

import asyncio
import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, IO, List, Optional, Set, Tuple

from eth_account import Account
from textual.app import App, ComposeResult
from textual.widgets import Header, Footer, TabbedContent, TabPane
from textual.binding import Binding
from textual import work

from hyperagent import config
from hyperagent.core.ai_limits import (
    AI_STRATEGY_KEY,
    MAX_ANSWER_AGE_SEC,
    MAX_COIN_LEVERAGE,
    MAX_HOLD_HOURS,
    MAX_PRICE_MOVE_PCT,
    MAX_STOP_PCT,
    MAX_TOTAL_LEVERAGE,
    MIN_ORDER_NOTIONAL_USD,
    MIN_STOP_PCT,
    CloseAction,
    OpenAction,
    ReduceAction,
    TightenStopAction,
    check_open_action,
    check_trade_risk,
    validate_paper_mode,
)
from hyperagent.core.ai_trader import AITrader, ExecutionCallbacks
from hyperagent.core.state import ActivePosition, AgentState, PendingEntry, Signal
from hyperagent.core.client import HyperLiquidClient, TradeResult
from hyperagent.core.paper import PaperClient
from hyperagent.core.risk import MIN_ORDER_USD, RiskManager
from hyperagent.core.regime import RegimeDetector
from hyperagent.core.candle_cache import CandleCache
from hyperagent.core.store import (
    account_address, ai_state_path, load_state, lock_state, paper_account_path, save_state, state_path,
)
from hyperagent.core.records import DecisionRecorder, format_report, generate_report, list_record_files
from hyperagent.strategies.base import BaseStrategy
from hyperagent.strategies.trend_follower import TrendFollowerStrategy
from hyperagent.strategies.momentum import MomentumStrategy
from hyperagent.strategies.funding_sniper import FundingSniperStrategy
from hyperagent.strategies.volatility_breakout import VolatilityBreakoutStrategy
from hyperagent.strategies.pairs_reversion import PairsReversionStrategy
from hyperagent.tui.screens.dashboard import DashboardScreen
from hyperagent.tui.screens.strategy_config import StrategyConfigScreen
from hyperagent.tui.screens.trade_journal import TradeJournalScreen
from hyperagent.tui.screens.analytics import AnalyticsScreen
from hyperagent.tui.screens.confirm_kill_modal import ConfirmKillModal
from hyperagent.tui.screens.reconcile_modal import ReconcileModal
from hyperagent.onboarding.wizard import save_config
from hyperagent.tui.render import guarded
from hyperagent.tui.tuning_advice import suggest as _suggest_params, probe_alternatives

logger = logging.getLogger(__name__)

ACCOUNT_SYNC_INTERVAL = 30
# Entries stop when the last successful sync is older than this.
MAX_SYNC_AGE = 120
# metaAndAssetCtxs costs 20 of the 1200 weight/min allowed per IP, and
# funding/OI move slowly.
META_POLL_INTERVAL = 60
MAX_PRICE_OUTAGE = 30
# An order may not be sent later than this after its signal was generated.
MAX_SIGNAL_AGE = 60
# A pair is only a hedge if the second leg filled at least this much.
MIN_HEDGE_FILL = 0.9
# The exchange refuses an entry that arrives after its expiry, which is computed
# from our clock.
MAX_CLOCK_OFFSET = 10
# How long one leg may stay open alone while the other's outcome is unknown.
MAX_HEDGE_WAIT = 120
# Refusals that concern one coin: the next-best coin may still be traded.
COIN_REFUSALS = {
    "untracked_position", "not_tradeable", "duplicate_coin", "bar_already_traded",
    "cooldown", "correlation", "size_below_min", "no_price", "hedge_too_large",
}


class HyperAgentApp(App):
    """The main HyperAgent TUI application."""

    TITLE = "HyperAgent"
    SUB_TITLE = "Autonomous Trading Terminal for Hyperliquid"
    CSS_PATH = "tui/styles.tcss"

    BINDINGS = [
        Binding("d", "switch_tab('tab-dashboard')", "Dashboard"),
        Binding("s", "switch_tab('tab-strategy')", "Strategy"),
        Binding("j", "switch_tab('tab-journal')", "Journal"),
        Binding("n", "switch_tab('tab-analytics')", "Analytics"),
        Binding("k", "kill_positions", "Kill All"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, paper_lock: Optional[IO] = None):
        super().__init__()
        config.validate_mode()

        # Set when the user hits `q` or Ctrl-C. All background @work(thread=True)
        # loops poll this on each iteration and exit cleanly, so Textual's
        # shutdown-join doesn't hang. Without this, pressing `q` left workers
        # stuck in `while True` + `time.sleep(...)` and Textual waited
        # forever on executor join → the user had to Ctrl-C the process,
        # which raised KeyboardInterrupt deep inside asyncio.
        self._shutting_down: bool = False

        self.state = AgentState(mode=config.MODE)
        self.recorder = DecisionRecorder(
            mode=config.MODE,
            on_error=self.state.add_log,
        )
        self.recorder.seed_seen_from_disk()

        if config.MODE == "paper":
            self.client = PaperClient(account_lock=paper_lock)
            self.state.paper_starting_balance = self.client.starting_balance
            self.title = "HyperAgent [PAPER]"
            self.sub_title = (
                f"PAPER | Start: ${self.client.starting_balance:,.2f} | Balance: —"
            )
        else:
            self.client = HyperLiquidClient(testnet=True)
        self.risk = RiskManager(self.client, self.state, recorder=self.recorder)

        restored = load_state(self.state)
        if restored:
            self.state.add_log(
                f"[INIT] Restored {len(self.state.positions)} open position(s), "
                f"{len(self.state.trade_history)} past trade(s)"
            )
        self.risk.roll_daily()
        self.recorder.record(
            "restart",
            state=self.state,
            reason="restored" if restored else "fresh_start",
            extra={
                "starting_balance": getattr(self.client, "starting_balance", None),
                "peak_equity": self.state.peak_equity,
                "drawdown_stopped": self.state.drawdown_stopped,
            },
        )

        # Held for a whole entry, sync or reconciliation, network calls
        # included. Without it a sync that read the exchange just before an
        # entry filled would record the new position as closed.
        self._order_lock = threading.Lock()
        self._last_sync: float = 0.0  # monotonic; 0 = never
        self._reconcile_pending: bool = config.HL_RECONCILE_ON_BOOT
        self._persisted: Optional[tuple] = None
        self._failing: Set[str] = set()  # see _log_failure
        self._prices_ok_at: float = time.monotonic()
        self._price_outage: bool = False
        self._closers: List[threading.Thread] = []  # see _stop_monitor_cycle

        self.candle_cache = CandleCache(self.client.info)
        self.regime_detector = RegimeDetector(self.client.info, self.candle_cache)

        self.strategies = {
            "trend_follower": TrendFollowerStrategy(self.client.info, self.candle_cache),
            "momentum": MomentumStrategy(self.client.info, self.candle_cache),
            "funding_carry": FundingSniperStrategy(self.client.info, self.candle_cache),
            "volatility_breakout": VolatilityBreakoutStrategy(self.client.info, self.candle_cache),
            "pairs_reversion": PairsReversionStrategy(self.client.info, self.candle_cache),
        }
        # AI trader is strictly paper mode only.
        self.ai_trader: Optional[AITrader] = None
        if config.MODE == "paper":
            self.ai_trader = AITrader(
                client=self.client,
                state=self.state,
                risk=self.risk,
                candle_cache=self.candle_cache,
                recorder=self.recorder,
                callbacks=self._ai_callbacks(),
                mode=config.MODE,
            )
            if AI_STRATEGY_KEY in config.ENABLED_STRATEGIES:
                self.state.active_strategy = AI_STRATEGY_KEY
        elif AI_STRATEGY_KEY in config.ENABLED_STRATEGIES:
            raise ValueError("ai_trader is paper mode only.")
        # Timestamp of the last "Silent for Nm — see Tuning suggestions"
        # log line. We re-emit every SUGGESTIONS_REPEAT_INTERVAL_SEC while
        # the strategy stays silent so users who missed the first line
        # (joined late, scrolled past it) get another chance. 0 means no
        # line has been emitted for the current stale streak.
        self._silent_hint_last_emitted_at: float = 0.0

        self.state.add_log("[INIT] HyperAgent v2 starting up...")
        self.state.add_log(f"[INIT] Monitoring: {', '.join(config.MONITORED_ASSETS)}")
        self.state.add_log(
            f"[INIT] Strategies: {', '.join(self.strategies.keys())}"
        )
        enabled = ", ".join(sorted(config.ENABLED_STRATEGIES)) or "none"
        self.state.add_log(f"[INIT] Enabled strategies: {enabled}")
        self.state.add_log(f"[INIT] Default strategy: {self.state.active_strategy}")

    # ------------------------------------------------------------------
    # Compose
    # ------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent():
            with TabPane("Dashboard", id="tab-dashboard"):
                yield DashboardScreen(state=self.state)
            with TabPane("Strategy", id="tab-strategy"):
                yield StrategyConfigScreen(state=self.state)
            with TabPane("Journal", id="tab-journal"):
                yield TradeJournalScreen(state=self.state)
            with TabPane("Analytics", id="tab-analytics"):
                yield AnalyticsScreen(state=self.state)
        yield Footer()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def on_mount(self):
        """Start background workers and set up the refresh timer."""
        self.state.add_log("[INIT] Mounting TUI and starting workers...")

        # The default has 5 threads on a single-core machine: the background loops
        # would take them all and the kill switch would never get to run.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(32))

        # Start background loops
        self.run_price_feed()
        self.run_strategy()
        self.run_stop_loss_monitor()
        self.run_regime_detector()
        self.run_account_sync()
        if config.MODE == "paper" and self.ai_trader is not None:
            self.run_ai_trader()

        # Periodic UI refresh
        self.set_interval(
            config.DASHBOARD_REFRESH_RATE, self._refresh_display
        )

        if config.MODE == "paper":
            self.state.add_log(
                "[SAFETY] PAPER mode — live mainnet prices, pretend money "
                "(no private key, no signing, no /exchange requests)."
            )
        else:
            self.state.add_log(
                "[SAFETY] Testnet mode locked — mainnet trading is disabled."
            )
            self.state.add_log(
                "[RISK] Note: testnet deposits/withdrawals are not automatically "
                "adjusted in peak drawdown tracking."
            )
            key = config.HL_AGENT_PRIVATE_KEY
            if key and Account.from_key(key).address.lower() == account_address():
                warning = (
                    "Trading with the account's own key, which can also withdraw. "
                    "Run `hyperagent setup` to switch to an agent wallet."
                )
                self.state.add_log(f"[SAFETY] WARNING: {warning}")
                self.notify(warning, severity="warning", timeout=30)

    def on_unmount(self) -> None:
        # Also reached when the app exits without action_quit (e.g. a crash);
        # the worker threads would otherwise keep the process alive.
        self._shutting_down = True
        if self.ai_trader is not None:
            self.ai_trader.notify_shutdown()
        close_fn = getattr(self.client, "close", None)
        if callable(close_fn):
            close_fn()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_quit(self) -> None:
        """Signal workers to stop, then exit Textual.

        Overrides the default quit action so we can flip _shutting_down
        BEFORE Textual begins its shutdown sequence. Each background
        worker's `while not self._shutting_down:` loop notices on the
        next iteration (worst case one poll-interval later) and returns
        cleanly, so the executor join in asyncio shutdown completes
        promptly instead of hanging until Ctrl-C.
        """
        self._shutting_down = True
        if self.ai_trader is not None:
            self.ai_trader.notify_shutdown()
        self.exit()

    def _interruptible_sleep(self, seconds: float, step: float = 1.0) -> None:
        """Sleep that wakes up promptly when _shutting_down flips True.

        Plain time.sleep(N) blocks the worker for up to N seconds during
        shutdown — for the regime detector that's 300s. This helper
        sleeps in `step`-second chunks and returns early on shutdown so
        the worst-case shutdown delay is ~1 second regardless of the
        nominal interval.
        """
        end = time.monotonic() + seconds  # the wall clock can be set back
        while (remaining := end - time.monotonic()) > 0 and not self._shutting_down:
            time.sleep(min(step, remaining))

    def action_switch_tab(self, tab_id: str) -> None:
        """Switch to a specific tab by ID."""
        try:
            tabs = self.query_one(TabbedContent)
            tabs.active = tab_id
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Kill switch (force-close positions)
    # ------------------------------------------------------------------

    def action_kill_positions(self) -> None:
        """Bound to 'k' — confirm then flatten ALL open positions."""
        count = len(self.state.positions)
        self.app.push_screen(
            ConfirmKillModal(position_count=count),
            self._on_kill_confirmed_all,
        )

    def _on_kill_confirmed_all(self, confirmed: bool | None) -> None:
        """Callback from ConfirmKillModal."""
        if confirmed:
            self._run_force_close()

    @work(exclusive=False, thread=True, group="kill_switch")
    def _run_force_close(self) -> None:
        """Drive risk.force_close and pipe its log messages into the TUI log.

        Must run in a worker thread (not on the main loop) because it's
        invoked from a modal-dismiss callback, where `asyncio.run()` would
        error out with "cannot be called from a running event loop".
        exclusive=False so a second kill before the first finishes isn't
        silently dropped. Never waits for _order_lock: an entry in flight sees
        killed_at and is not sent, or closes its position as soon as it filled.
        """
        # Before force_close() looks at the positions: an entry tracks its position
        # first and checks this second, so one of the two always closes it.
        self.state.killed_at = time.time()
        for entry in list(self.state.pending_entries):
            self.state.add_log(
                f"[KILL] The outcome of the {entry.signal.coin} entry order is not known "
                "yet; if it filled, it is closed as soon as that is confirmed"
            )
        try:
            messages = asyncio.run(self.risk.force_close())
            for msg in messages:
                self.state.add_log(msg)
        except Exception as exc:
            self.state.add_log(f"[KILL] ERROR: {exc}")
            logger.exception("Kill switch error")
        self._persist()

    # ------------------------------------------------------------------
    # UI refresh (called by set_interval from the main thread)
    # ------------------------------------------------------------------

    def _refresh_display(self) -> None:
        """Push latest state into all screen widgets."""
        if self.state.mode == "paper":
            bal = f"${self.state.account_value:,.2f}" if self.state.account_value > 0 else "—"
            self.sub_title = (
                f"PAPER | Start: ${self.state.paper_starting_balance:,.2f} | Balance: {bal}"
            )
        if self.state.flash_stop_loss:
            self.state.flash_stop_loss = False
            guarded(
                self.state, "stop-loss flash",
                lambda: self.screen_stack[0].query_one(DashboardScreen).flash_stop_loss(),
            )

        for name, screen, method in (
            ("dashboard", DashboardScreen, "refresh_data"),
            ("journal", TradeJournalScreen, "refresh_journal"),
            ("analytics", AnalyticsScreen, "refresh_data"),
            ("strategy", StrategyConfigScreen, "refresh_state"),
        ):
            # The query must run inside the guard; a modal on top hides these.
            guarded(
                self.state, name,
                lambda s=screen, m=method: [
                    getattr(w, m)(self.state) for w in self.screen_stack[0].query(s)
                ],
            )

        # Tab-label badge: an amber bullet on "Strategy" when there are
        # live coaching suggestions. Dashboard users see it via peripheral
        # vision without having to read the Tick row in detail.
        self._update_strategy_tab_badge()

    # ------------------------------------------------------------------
    # Background workers
    # ------------------------------------------------------------------

    @work(exclusive=True, thread=True, group="price_feed")
    def run_price_feed(self):
        """Fetch prices every PRICE_POLL_INTERVAL seconds."""
        self.state.add_log("[PRICE] Price feed worker started")

        # Escalating backoff for repeated rate-limits. Resets to 0 on a
        # successful price fetch, so single 429s don't compound forever.
        # Sequence: 30s, 60s, 120s, 240s, then capped.
        consecutive_429s = 0
        next_meta = 0.0

        while not self._shutting_down:
            try:
                prices = asyncio.run(self.client.get_prices())
                if prices:  # {} means the client is still backing off
                    consecutive_429s = 0
                # A held coin that was switched off still needs its price and
                # funding, or its strategy could never close it.
                wanted = set(config.MONITORED_ASSETS)
                wanted |= {p.coin for p in list(self.state.positions)}
                if self.ai_trader is not None:
                    wanted |= set(self.ai_trader.universe.get_coins())
                self.state.prices = {
                    coin: price
                    for coin, price in (prices or self.state.prices).items()
                    if coin in wanted
                }
                if prices:
                    self.state.prices_updated_wall = time.time()

                # Other failures than a rate limit (SDK shape change, malformed
                # response) must not kill the price loop, nor stay invisible.
                if time.monotonic() >= next_meta:
                    next_meta = time.monotonic() + META_POLL_INTERVAL
                    try:
                        self._refresh_funding(wanted)
                    except Exception as exc:
                        logger.exception("meta/funding fetch failed")
                        self.state.add_log(
                            f"[PRICE] funding/OI fetch error: {str(exc)[:80]}"
                        )

            except Exception as exc:
                msg = str(exc)
                # The client now normalises 429s to a short RuntimeError
                # message, so detection is clean and logs fit on one line.
                if "429" in msg or "rate-limited" in msg.lower():
                    consecutive_429s += 1
                    # 30, 60, 120, 240, then cap at 300s (5 min)
                    backoff = min(30 * (2 ** (consecutive_429s - 1)), 300)
                    self.state.add_log(
                        f"[PRICE] Rate-limited (x{consecutive_429s}) — backing off {backoff}s"
                    )
                    self._interruptible_sleep(backoff)
                    continue
                # Non-429 errors: log a single short line, no multi-line dump.
                self.state.add_log(f"[PRICE] Error: {msg[:80]}")
                logger.exception("Price feed error")

            self._interruptible_sleep(config.PRICE_POLL_INTERVAL)

    def _refresh_funding(self, wanted: Set[str]) -> None:
        """Replace funding and open interest. Rates that cannot be refreshed
        keep their old timestamp, so the strategies can tell they are stale."""
        meta = asyncio.run(self.client.get_meta_and_asset_ctxs())
        if not meta:  # rate-limited
            return
        ctxs = {
            asset["name"]: ctx
            for asset, ctx in zip(meta[0]["universe"], meta[1])
            if asset["name"] in wanted
        }
        self.state.open_interest = {
            c: float(ctx["openInterest"]) for c, ctx in ctxs.items() if ctx.get("openInterest")
        }
        self.state.funding_rates = {
            c: float(ctx["funding"]) for c, ctx in ctxs.items() if ctx.get("funding") is not None
        }
        self.state.funding_updated = time.time()

    @work(exclusive=True, thread=True, group="strategy")
    def run_strategy(self):
        """Run the active strategy — fast loop, instant execution."""
        self.state.add_log("[STRATEGY] Strategy worker started")
        self._interruptible_sleep(3)
        next_exits = 0.0

        while not self._shutting_down:
            try:
                # Stop only blocks entries; open positions stay managed.
                if time.monotonic() >= next_exits:
                    next_exits = time.monotonic() + config.STRATEGY_POLL_INTERVAL
                    self._run_strategy_exits()

                strategy_name = self.state.active_strategy
                # When ai_trader is enabled, it must be the only strategy that can open trades.
                if AI_STRATEGY_KEY in config.ENABLED_STRATEGIES or strategy_name == AI_STRATEGY_KEY:
                    self._interruptible_sleep(1)
                    continue
                strategy = self.strategies.get(strategy_name)
                if (
                    not self.state.is_running
                    or not strategy
                    or strategy_name not in config.ENABLED_STRATEGIES
                ):
                    self._interruptible_sleep(1)
                    continue

                self._strategy_tick(strategy_name, strategy)

            except Exception as exc:
                self.state.add_log(f"[STRATEGY] Error: {exc}")
                logger.exception("Strategy error")

            self._interruptible_sleep(config.STRATEGY_POLL_INTERVAL)

    def _strategy_tick(self, strategy_name: str, strategy: BaseStrategy) -> None:
        """Trade the best signal, or the next-best one if its coin is refused."""
        tradeable = asyncio.run(self.client.tradeable_coins())
        self.state.skip_coins = set(config.MONITORED_ASSETS) - tradeable
        fired = False

        for attempt in range(len(config.MONITORED_ASSETS) + 1):
            # Attach a fresh diagnostics record BEFORE invoking the
            # strategy. The strategy mutates it via reject()/note_candidate()
            # so the dashboard can render *why* a tick produced no signal.
            diag = strategy.begin_tick(strategy_name)
            signal = asyncio.run(strategy.generate_signal(self.state))

            # Finalize the diagnostics record and publish it atomically.
            # Single pointer-swap — dashboard readers get a consistent
            # snapshot without needing a lock.
            diag.finished_at = time.time()
            if signal:
                fired = True
                diag.signal_fired = True
                diag.signal_coin = signal.coin
                diag.signal_direction = signal.direction
                diag.signal_score = signal.score
            self.state.last_tick = diag
            self.state.last_tick_time = diag.finished_at

            # Compact one-line heartbeat — proves the loop is alive AND
            # shows the user WHY nothing fired. One line per tick so the
            # 100-line log buffer isn't flooded.
            if attempt == 0:
                self.state.add_log(
                    f"[TICK {strategy_name} {diag.elapsed_ms}ms] {diag.summary()}"
                )
            if not signal:
                break

            self.state.add_log(
                f"[SIGNAL] {signal.strategy}: {signal.direction} {signal.coin} "
                f"score={signal.score:.0f} ({signal.confidence})"
            )
            if self._handle_signal(signal) not in COIN_REFUSALS:
                break
            self.state.skip_coins = self.state.skip_coins | {signal.coin}

        if self.state.is_running and self.state.active_strategy == strategy_name:
            self._update_coaching_surface(fired)

    def _update_coaching_surface(self, signal_fired: bool) -> None:
        """Maintain state.silent_tick_count + state.active_suggestions.

        Single source of truth consumed by three UI surfaces:
          - DashboardScreen's StrategyTickPanel (inline suggestion line)
          - TabbedContent's Strategy tab label (amber badge)
          - StrategyConfigScreen's SuggestionsPanel (full details)

        Called once per strategy tick. Also emits the
        Dashboard log hint (repeating every SUGGESTIONS_REPEAT_INTERVAL_SEC
        while silent).
        """
        if signal_fired:
            # Fresh signal — clear everything. Next streak will re-emit.
            self.state.silent_tick_count = 0
            self.state.active_suggestions = []
            self.state.active_alternatives = []
            self._silent_hint_last_emitted_at = 0.0
            return

        self.state.silent_tick_count += 1
        tick = self.state.last_tick

        if (
            tick is None
            or self.state.silent_tick_count < config.SUGGESTIONS_STALE_TICKS
        ):
            # Not silent long enough to coach yet. Keep lists empty so
            # renderers stay quiet.
            self.state.active_suggestions = []
            self.state.active_alternatives = []
            return

        # Above threshold — compute suggestions from the diagnostic record.
        self.state.active_suggestions = _suggest_params(
            self.state.active_strategy, tick
        )
        # Alt-strategy hints only above the strong threshold to avoid
        # "try X" suggestions before the user has had time to try tuning.
        if self.state.silent_tick_count >= config.SUGGESTIONS_STALE_TICKS_STRONG:
            self.state.active_alternatives = probe_alternatives(
                current=self.state.active_strategy, state=self.state
            )
        else:
            self.state.active_alternatives = []

        # Repeat log line at cadence so users who missed it (joined late,
        # scrolled past it) get reminded. First emission when we first
        # cross the threshold.
        now = time.time()
        since_last = now - self._silent_hint_last_emitted_at
        if (
            self._silent_hint_last_emitted_at == 0.0
            or since_last >= config.SUGGESTIONS_REPEAT_INTERVAL_SEC
        ):
            minutes = int(
                self.state.silent_tick_count
                * config.STRATEGY_POLL_INTERVAL
                / 60
            )
            self.state.add_log(
                f"[STRATEGY] Silent for {minutes}m — see "
                f"'Tuning suggestions' on the Strategy tab (press s)"
            )
            self._silent_hint_last_emitted_at = now

    # ------------------------------------------------------------------
    # Entries (strategy worker thread)
    # ------------------------------------------------------------------

    @staticmethod
    def _legs(signal: Signal) -> List[Tuple[str, str]]:
        legs = [(signal.coin, signal.direction)]
        if signal.hedge_coin and signal.hedge_direction:
            legs.append((signal.hedge_coin, signal.hedge_direction))
        return legs

    def _handle_signal(self, signal: Signal) -> Optional[str]:
        """Open the signal's trade, or return the reason why a gate refused it."""
        self.recorder.record(
            "signal",
            state=self.state,
            coin=signal.coin,
            strategy=signal.strategy,
            direction=signal.direction,
            score=signal.score,
            reason=signal.reason,
        )
        # Bounded wait: this thread also runs the strategy exits.
        reason = "sync_in_progress"
        if self._order_lock.acquire(timeout=10):
            try:
                reason = self._entry_blocker(signal) or self._execute_signal(signal)
            except Exception as exc:
                reason = "error"
                self.state.add_log(f"[TRADE] ERROR on {signal.coin}: {exc}")
                logger.exception("Trade execution error")
            finally:
                self._order_lock.release()
        if reason:
            self.state.add_log(f"[RISK] {signal.coin} entry refused: {reason}")
            self.state.add_rejected_signal(signal, reason)
            self.recorder.record(
                "refusal",
                state=self.state,
                coin=signal.coin,
                strategy=signal.strategy,
                direction=signal.direction,
                score=signal.score,
                reason=reason,
            )
        self._persist()
        return reason

    def _entry_blocker(self, signal: Signal) -> Optional[str]:
        """Return why this signal must not be traded, or None."""
        if AI_STRATEGY_KEY in config.ENABLED_STRATEGIES and signal.strategy != AI_STRATEGY_KEY:
            return "ai_trader_exclusive"
        if signal.strategy == AI_STRATEGY_KEY:
            if (
                config.MODE != "paper"
                or self.state.mode != "paper"
                or getattr(self.client, "exchange", None) is not None
            ):
                return "not_paper_mode"
        if signal.strategy not in config.ENABLED_STRATEGIES:
            return "strategy_disabled"
        if not self.state.is_running or self._shutting_down:
            return "stopped"
        if self.recorder.write_failed:
            return "records_unavailable"
        if self.state.pending_entries:
            return "pending_entry"
        if not self._persist():
            return "state_not_saved"
        if not self._last_sync or time.monotonic() - self._last_sync > MAX_SYNC_AGE:
            return "not_synced"
        offset = self.client.clock_offset
        if offset is None or abs(offset) > MAX_CLOCK_OFFSET:
            return "clock_offset"  # _sync_positions logs the details

        legs = self._legs(signal)
        tradeable = asyncio.run(self.client.tradeable_coins())
        with self.state._lock:
            open_coins = {p.coin for p in self.state.positions}
            unmanaged = self.state.untracked_coins | self.state.reconciliation_ignored
            traded_bars = {
                (t.signal.coin, t.signal.bar_ts)
                for t in self.state.positions + self.state.trade_history
            }

        is_ai = signal.strategy == AI_STRATEGY_KEY
        for coin, direction in legs:
            if coin in unmanaged:
                return "untracked_position"
            if coin not in tradeable:
                return "not_tradeable"
            if coin in open_coins:
                return "duplicate_coin"
            if coin in self.state.closing or self.risk._unproven(coin):
                return "cooldown"
            if not is_ai:
                if signal.bar_ts is not None and (coin, signal.bar_ts) in traded_bars:
                    return "bar_already_traded"
                if not self.risk.is_cooled_down(coin):
                    return "cooldown"
                if not self.risk.check_correlation_guard(coin, direction):
                    return "correlation"

        drawdown_block = self.risk.check_drawdown_limits()
        if drawdown_block:
            return drawdown_block
        if is_ai:
            return None

        if len(open_coins) + len(legs) > config.MAX_CONCURRENT_POSITIONS:
            return "max_positions"
        if not self.risk.check_net_directional(signal.direction):
            return "net_directional"
        if not self.risk.check_daily_limits():
            return "daily_loss_or_maxpos"
        return None

    def _execute_signal(self, signal: Signal) -> Optional[str]:
        """Open every leg of the signal. Returns a reason if nothing was sent."""
        legs = self._legs(signal)
        prices = asyncio.run(self.client.get_exchange_prices())
        sizes = []
        notional_usd = 0.0
        for coin, _ in legs:
            price = prices.get(coin, 0)
            if price <= 0:
                return "no_price"
            # 0 when the dynamic scalars push the notional below
            # MIN_POSITION_SIZE_USD: wait for a better setup instead.
            if sizes and signal.hedge_ratio:
                # Sized from the primary, not by its own volatility: otherwise
                # the pair is a directional bet and not the spread we measured.
                hedge_usd = notional_usd * signal.hedge_ratio
                if hedge_usd > config.MAX_POSITION_SIZE_USD:
                    return "hedge_too_large"
                size = self.client.format_size(hedge_usd / price, coin)
                if size * price < MIN_ORDER_USD:
                    return "size_below_min"
            else:
                size = self.risk.calculate_position_size(coin, price, signal)
            if size <= 0:
                return "size_below_min"
            sizes.append(size)
            notional_usd += size * price
        if not self.risk.check_total_exposure(notional_usd):
            return "exposure"

        primary = self._open_leg(signal, sizes[0])
        if primary is None or len(legs) == 1 or not self._is_open(primary):
            return None

        # Same pair_id on both legs: the risk manager closes them together.
        hedge = self._open_leg(
            replace(
                signal,
                coin=signal.hedge_coin,
                direction=signal.hedge_direction,
                reason=f"Hedge leg for {signal.coin}",
                hedge_coin=None,
                hedge_direction=None,
            ),
            sizes[1] * min(1.0, primary.size / sizes[0]),
            primary=primary,
        )
        if hedge is None and self.state.pending_entries:
            # It may have filled. Keep the primary until that is settled; if it
            # did not, _exit_reason closes the primary.
            return None
        # The primary may also have been stopped out while the hedge filled.
        if hedge is None or not self._is_open(primary):
            leftover = [p for p in (primary, hedge) if p and self._is_open(p)]
            if leftover:
                self.state.add_log(
                    f"[TRADE] Pair {signal.coin}/{signal.hedge_coin} is incomplete; "
                    f"closing {leftover[0].coin} to avoid naked exposure"
                )
                self._close(leftover, tag="TRADE", reason="hedge_failed")
        return None

    def _open_leg(
        self, signal: Signal, size: float, primary: Optional[ActivePosition] = None
    ) -> Optional[ActivePosition]:
        """Send one market order. Returns the position if it is open and protected.

        *primary* is the leg already open when this one hedges it.
        """
        coin = signal.coin
        cloid = f"0x{secrets.token_hex(16)}"
        entry = PendingEntry(
            signal=signal, cloid=cloid, size=size,
            is_hedge=primary is not None, created_at=time.time(),
            trade_id=cloid,
        )

        def before_send() -> Optional[str]:
            """The last step before the order leaves; a reason aborts it."""
            entry.created_at = time.time()
            with self.state._lock:
                self.state.pending_entries.append(entry)
            if not self._persist():
                return "state_not_saved"
            # The price and leverage requests may have taken a while.
            if self.state.drawdown_stopped:
                return "drawdown_stop"
            if self.state.killed_at >= signal.timestamp:
                return "kill_switch"
            if primary is not None:
                if not self._is_open(primary):
                    return "the primary leg was closed"
            else:
                if not self.state.is_running or self._shutting_down:
                    return "stopped"
                now_ts = (
                    self.ai_trader._now()
                    if (signal.strategy == AI_STRATEGY_KEY and self.ai_trader is not None)
                    else time.time()
                )
                max_age = MAX_ANSWER_AGE_SEC if signal.strategy == AI_STRATEGY_KEY else MAX_SIGNAL_AGE
                if abs(now_ts - signal.timestamp) > max_age:
                    return "signal_too_old"
            order_extra = {
                "side": "buy" if signal.direction == "LONG" else "sell",
                "size": size,
                "cloid": cloid,
                "is_entry": True,
            }
            if signal.plan:
                order_extra["plan"] = signal.plan
            if signal.prompt_version:
                order_extra["prompt_version"] = signal.prompt_version
            if not self.recorder.record(
                "order",
                state=self.state,
                coin=coin,
                strategy=signal.strategy,
                direction=signal.direction,
                score=signal.score,
                reason=signal.reason,
                trade_id=entry.trade_id,
                extra=order_extra,
            ):
                return "records_unavailable"
            return None

        try:
            result = asyncio.run(self.client.place_market_order(
                coin, "buy" if signal.direction == "LONG" else "sell", size,
                cloid=entry.cloid, before_send=before_send,
            ))
        except Exception as exc:
            logger.exception("Order for %s failed", coin)
            if entry not in self.state.pending_entries:  # failed before sending
                self._drop_entry(entry, str(exc))
                return None
            self.state.add_log(f"[TRADE] No reply to the {coin} order: {exc}")
            return self._settle_entry(entry)

        if not result.success:
            self._drop_entry(entry, result.error_message)
            return None
        return self._entry_filled(entry, result)

    def _drop_entry(self, entry: PendingEntry, why: Optional[str]) -> None:
        """Forget an entry order that certainly did not fill."""
        coin = entry.signal.coin
        self.state.add_log(f"[TRADE] Failed: {why} (coin={coin} size={entry.size})")
        with self.state._lock:
            self.state.pending_entries = [
                e for e in self.state.pending_entries if e is not entry
            ]
            # Cooldown, so a persistent rejection isn't resent on every tick.
            self.state.last_trade_time[coin] = time.time()
        self._persist()

    def _settle_entry(self, entry: PendingEntry) -> Optional[ActivePosition]:
        """Ask the exchange what became of an order whose reply never arrived.

        Caller must hold _order_lock. The entry stays pending, which blocks all
        other entries, until there is a definite answer.
        """
        coin = entry.signal.coin
        try:
            result = asyncio.run(
                self.client.resolve_entry(
                    coin, entry.cloid, entry.created_at, entry.signal.direction == "LONG"
                )
            )
        except Exception as exc:
            self._log_failure(
                entry.cloid,
                f"[TRADE] ERROR: outcome of the {coin} order is unknown ({exc}) — "
                "no entries until the exchange confirms it",
            )
            return None
        self._failing.discard(entry.cloid)
        if result is None:
            self._drop_entry(entry, "the order never filled")
            return None
        return self._entry_filled(entry, result)

    def _entry_filled(
        self, entry: PendingEntry, result: TradeResult
    ) -> Optional[ActivePosition]:
        """Track and protect a filled entry. None if it had to be closed again."""
        signal, entry_price = entry.signal, result.executed_price
        is_long = signal.direction == "LONG"
        sl_pct = signal.stop_loss_pct or config.INITIAL_STOP_PCT
        tp_pct = signal.take_profit_pct or config.TAKE_PROFIT_PCT
        trail_pct = signal.trailing_stop_pct or config.TRAILING_STOP_PCT
        sign = 1 if is_long else -1
        is_ai = signal.strategy == AI_STRATEGY_KEY
        fmt_px = getattr(self.client, "format_price", None)
        raw_sl = entry_price * (1 - sign * sl_pct)
        if entry.is_hedge:
            # A hedge leg has no profit target of its own.
            tp_price = entry_price * (2 if is_long else 0.5)
        else:
            raw_tp = entry_price * (1 + sign * tp_pct)
            tp_price = fmt_px(raw_tp, signal.coin) if (is_ai and callable(fmt_px)) else raw_tp

        sl_price = fmt_px(raw_sl, signal.coin) if (is_ai and callable(fmt_px)) else raw_sl
        trail_price = 0.0 if is_ai else entry_price * (1 - sign * trail_pct)
        max_hold_sec = (
            min(signal.max_hold_seconds, MAX_HOLD_HOURS * 3600.0)
            if signal.max_hold_seconds > 0
            else (MAX_HOLD_HOURS * 3600.0 if is_ai else 0.0)
        )

        trade_id = entry.trade_id or entry.cloid
        position = ActivePosition(
            coin=signal.coin,
            side="long" if is_long else "short",
            entry_price=entry_price,
            current_price=entry_price,
            size=result.executed_size,
            stop_loss_price=sl_price,
            take_profit_price=tp_price,
            trailing_stop_price=trail_price,
            high_water_mark=entry_price,
            signal=signal,
            # A fill that was looked up has the exchange's time, right even if our
            # clock was fast.
            entry_time=min(entry.created_at, result.timestamp),
            pair_id=signal.pair_id,
            trade_id=trade_id,
            plan=signal.plan,
            max_hold_seconds=max_hold_sec,
        )
        self.recorder.record_fill_once(
            result.fill_id or f"entry:{result.order_id or entry.cloid}",
            coin=signal.coin,
            side="buy" if is_long else "sell",
            size=result.executed_size,
            price=entry_price,
            fee=result.fee,
            closed_pnl=0.0,
            is_entry=True,
            order_id=result.order_id,
            trade_id=trade_id,
            strategy=signal.strategy,
            direction=signal.direction,
            reason=signal.reason,
            spread=getattr(result, "spread", None),
            state=self.state,
            timestamp=result.timestamp,
        )
        self.state.add_log(
            f"[TRADE] Opened {signal.direction} {signal.coin} size={position.size} "
            f"@ ${entry_price:,.6g} SL={sl_pct:.1%} Trail={trail_pct:.1%}"
            + (" (hedge)" if entry.is_hedge else f" TP={tp_pct:.1%}")
        )
        if not self._track_and_protect(position, entry):
            return None
        if entry.is_hedge and position.size < MIN_HEDGE_FILL * entry.size:
            self.state.add_log(
                f"[TRADE] Hedge {signal.coin} filled only {position.size:g} of "
                f"{entry.size:g}; closing the pair"
            )
            with self.state._lock:
                pair = [
                    p for p in self.state.positions
                    if p is position or (p.pair_id and p.pair_id == position.pair_id)
                ]
            self._close(pair, tag="TRADE", reason="hedge_failed")
            return None
        return position

    def _track_and_protect(
        self, position: ActivePosition, entry: Optional[PendingEntry] = None
    ) -> bool:
        """Track a position and place its native stop; close it if that fails."""
        with self.state._lock:
            # Together, so that every saved state has exactly one of the two.
            self.state.positions.append(position)
            self.state.pending_entries = [
                e for e in self.state.pending_entries if e is not entry
            ]
            self.state.last_trade_time[position.coin] = time.time()
        self._persist()
        if entry and self.state.drawdown_stopped:
            self._close([position], tag="RISK", reason="drawdown_stop")
            if not self._is_open(position):
                return False
        if entry and self.state.killed_at >= entry.signal.timestamp:
            self._close([position], tag="KILL", reason="manual")
            if not self._is_open(position):
                return False
        try:
            if asyncio.run(self.risk.on_position_opened(position)):
                return True
        except Exception as exc:
            self.state.add_log(f"[RISK] ERROR placing stops for {position.coin}: {exc}")
            logger.exception("on_position_opened failed")
        self.state.add_log(
            f"[RISK] {position.coin} has no native stop on the exchange — closing it"
        )
        self._close([position], tag="RISK", reason="no_native_stop")
        return False

    # ------------------------------------------------------------------
    # Exits
    # ------------------------------------------------------------------

    def _is_open(self, position: ActivePosition) -> bool:
        with self.state._lock:
            return any(p is position for p in self.state.positions)

    def _close(self, positions: List[ActivePosition], tag: str, reason: str) -> None:
        self._close_exits([(pos, tag, reason) for pos in positions])

    def _close_exits(self, exits: List[Tuple[ActivePosition, str, str]]) -> None:
        """Close through the risk manager, which retries whatever stays open."""
        try:
            for msg in asyncio.run(self.risk.close_all(exits)):
                self.state.add_log(msg)
        except Exception as exc:
            self.state.add_log(f"[RISK] ERROR closing positions: {exc}")
            logger.exception("close_positions failed")
        self._persist()

    def _run_strategy_exits(self) -> None:
        """Close positions whose own strategy asks for it."""
        for pos in list(self.state.positions):
            # Closing one leg of a pair closes its sibling too.
            if not self._is_open(pos):
                continue
            try:
                reason = self._exit_reason(pos)
            except Exception as exc:
                self.state.add_log(f"[EXIT] ERROR: exit check for {pos.coin} failed: {exc}")
                logger.exception("Exit check failed for %s", pos.coin)
                continue
            if reason:
                self._close([pos], tag="EXIT", reason=reason)

    def _exit_reason(self, pos: ActivePosition) -> Optional[str]:
        with self.state._lock:
            has_sibling = any(
                p.pair_id == pos.pair_id and p is not pos for p in self.state.positions
            ) or any(
                e.signal.pair_id == pos.pair_id
                and time.time() - e.created_at < MAX_HEDGE_WAIT
                for e in self.state.pending_entries
            )
        # E.g. the app was killed between opening the two legs.
        if pos.pair_id and not has_sibling:
            return "hedge_missing"
        strategy = self.strategies.get(pos.signal.strategy)
        if strategy is None:
            return None
        return asyncio.run(strategy.should_exit(pos, self.state))

    def _log_failure(self, key: str, message: str) -> None:
        """Log something that is retried every few seconds once per outage.
        Remove *key* from _failing when it works again."""
        first = key not in self._failing
        logger.error(message, exc_info=first)
        if first:
            self._failing.add(key)
            self.state.add_log(message)

    def _persist(self) -> bool:
        """Save the state if anything worth keeping changed since the last save.
        False if the file on disk is out of date."""
        state = self.state
        with state._lock:
            snapshot = (
                state.daily_pnl, state.daily_date, state.total_trades,
                len(state.trade_history), sum(t.pnl for t in state.trade_history),
                tuple(state.last_trade_time.items()),
                tuple(
                    (p.coin, p.side, p.size, p.entry_price, p.stop_loss_price,
                     p.take_profit_price, p.trailing_stop_price, p.high_water_mark,
                     p.plan, p.max_hold_seconds)
                    for p in state.positions
                ),
                tuple(e.cloid for e in state.pending_entries),
                sum(len(t.unsettled) for t in state.trade_history), state.killed_at,
                state.peak_equity, state.drawdown_stopped, state.drawdown_stopped_at,
            )
        if snapshot == self._persisted:
            return True
        try:
            save_state(state)
        except Exception as exc:
            self._log_failure(
                "save", f"[STATE] ERROR: could not save state, entries blocked: {exc}"
            )
            return False
        self._persisted = snapshot
        self._failing.discard("save")
        return True

    @work(exclusive=True, thread=True, group="stop_loss")
    def run_stop_loss_monitor(self):
        """Check trailing stops every STOP_LOSS_POLL_INTERVAL seconds."""
        self.state.add_log("[RISK] Stop-loss monitor started")

        while not self._shutting_down:
            try:
                self._stop_monitor_cycle()
            except Exception as exc:
                self.state.add_log(f"[RISK] ERROR in stop monitor: {exc}")
                logger.exception("Stop-loss monitor error")

            self._interruptible_sleep(config.STOP_LOSS_POLL_INTERVAL)
        # The app ends after this worker: closes still running must be booked and
        # saved first. Every request in them has a timeout.
        self._join_closers()

    def _join_closers(self) -> None:
        for thread in self._closers:
            thread.join()

    def _stop_monitor_cycle(self) -> None:
        if self.state.positions:
            self._refresh_position_prices()
            # Runs even without fresh prices: it also retries failed closes.
            messages, exits = self.risk.find_exits()
            for msg in messages:
                self.state.add_log(msg)
            if any("[STOP-LOSS TRIGGERED]" in msg for msg in messages):
                self.state.flash_stop_loss = True
            self._closers = [t for t in self._closers if t.is_alive()]
            if exits:
                # On its own: a hanging close must not delay the next price check.
                closer = threading.Thread(target=self._close_exits, args=(exits,))
                self._closers.append(closer)
                closer.start()
        else:
            self._prices_ok_at = time.monotonic()
            self._price_outage = False
        self._persist()

    def _refresh_position_prices(self) -> None:
        """Mark positions to the exchange they trade on, and report outages."""
        coins = {p.coin for p in self.state.positions}
        error = ""
        try:
            prices = asyncio.run(self.client.get_exchange_prices())
        except Exception as exc:
            prices, error = {}, f": {exc}"
            logger.warning("Exchange prices unavailable: %s", exc)
        if prices:
            self.risk.update_position_prices(prices)

        missing = coins - prices.keys()
        if not missing:
            if self._price_outage:
                self.state.add_log("[RISK] Exchange prices are back — stops active again")
            self._prices_ok_at = time.monotonic()
            self._price_outage = False
        elif (
            not self._price_outage
            and time.monotonic() - self._prices_ok_at > MAX_PRICE_OUTAGE
        ):
            self._price_outage = True
            self.state.add_log(
                f"[RISK] ERROR: no price for {', '.join(sorted(missing))} in over "
                f"{MAX_PRICE_OUTAGE}s{error} — software stops are BLIND, only native "
                "exchange stops protect these positions"
            )

    # ------------------------------------------------------------------
    # AI Trader worker & callbacks (paper mode only)
    # ------------------------------------------------------------------

    def _ai_callbacks(self) -> ExecutionCallbacks:
        return ExecutionCallbacks(
            execute_open=self._ai_execute_open,
            execute_close=self._ai_execute_close,
            execute_reduce=self._ai_execute_reduce,
            execute_tighten_stop=self._ai_execute_tighten_stop,
        )

    @work(exclusive=True, thread=True, group="ai_trader")
    def run_ai_trader(self) -> None:
        """Own worker thread for hourly AI trader decisions (paper mode only)."""
        if config.MODE != "paper" or self.state.mode != "paper" or self.ai_trader is None:
            return
        self.state.add_log("[AI] AI trader worker started (paper mode only)")
        while not self._shutting_down:
            try:
                # Refresh the weekly top-15 coin list outside the decision cycle.
                if self.ai_trader.universe.needs_refresh(self.ai_trader._now()):
                    self.ai_trader.refresh_universe_if_needed()
                if (
                    self.state.is_running
                    and self.state.active_strategy == AI_STRATEGY_KEY
                    and AI_STRATEGY_KEY in config.ENABLED_STRATEGIES
                    and config.MODE == "paper"
                    and self.state.mode == "paper"
                ):
                    outcome = self.ai_trader.run_scheduled_if_due()
                    if outcome is not None and outcome.skipped_reason in (
                        "prices_stale", "funding_stale", "equity_stale", "equity_missing"
                    ):
                        self._interruptible_sleep(30)
                        continue
                self.ai_trader.publish_status()
            except Exception as exc:
                self.state.add_log(f"[AI] Worker error: {exc}")
                logger.exception("AI trader worker error")
            self._interruptible_sleep(5)

    def _ai_execute_open(
        self,
        action: OpenAction,
        snapshot_time: float,
        answer_time: float,
        snapshot_prices: Dict[str, float],
        prompt_version: str,
    ) -> Tuple[bool, Optional[str], str]:
        if (
            config.MODE != "paper"
            or self.state.mode != "paper"
            or getattr(self.client, "exchange", None) is not None
            or self.ai_trader is None
        ):
            return False, "not_paper_mode", ""

        sig = Signal(
            coin=action.coin,
            direction="LONG" if action.side == "long" else "SHORT",
            strategy=AI_STRATEGY_KEY,
            score=100.0,
            confidence=action.confidence.upper(),
            reason=action.plan,
            timestamp=min(snapshot_time, answer_time),
            stop_loss_pct=action.stop_pct / 100.0,
            take_profit_pct=action.target_pct / 100.0,
            trailing_stop_pct=0.0,
            plan=action.plan,
            max_hold_seconds=min(action.max_hold_hours, MAX_HOLD_HOURS) * 3600.0,
            prompt_version=prompt_version,
        )

        if not self._order_lock.acquire(timeout=10):
            return False, "sync_in_progress", ""
        try:
            blocker = self._entry_blocker(sig)
            if blocker:
                return False, blocker, ""

            prices = asyncio.run(self.client.get_exchange_prices())
            price = prices.get(action.coin, 0.0)
            snap_px = snapshot_prices.get(action.coin, 0.0)
            if price <= 0 or snap_px <= 0:
                return False, "no_price", ""
            if abs(price - snap_px) / snap_px > MAX_PRICE_MOVE_PCT + 1e-12:
                return False, "price_moved", ""

            equity = self.state.account_value
            if equity <= 0:
                return False, "equity_unknown", ""

            # Re-verify every limit against live state inside _order_lock.
            tradeable = set(asyncio.run(self.client.tradeable_coins()))
            ctx = self.ai_trader._live_eval_context(
                snapshot_time=snapshot_time,
                answer_time=answer_time,
                snapshot_prices=snapshot_prices,
                current_prices=prices,
                tradeable=tradeable,
            )
            decision = check_open_action(
                action,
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
                ai_state_error=ctx.ai_state_error,
            )
            if not decision.accepted or not decision.computed_notional_usd:
                return False, decision.reason or "limit_refused", ""

            size = self.client.format_size(decision.computed_notional_usd / price, action.coin)
            if size <= 0:
                return False, "size_below_min", ""
            actual_notional = size * price
            if actual_notional < MIN_ORDER_NOTIONAL_USD - 1e-9:
                return False, "below_min_order_notional", ""
            if actual_notional > equity * MAX_COIN_LEVERAGE + 1e-9:
                return False, "coin_leverage_limit", ""

            existing_notional = sum(
                p.size * (prices.get(p.coin) or p.current_price or p.entry_price)
                for p in list(self.state.positions)
            ) + max(0.0, float(self.state.untracked_notional))
            if existing_notional + actual_notional > equity * MAX_TOTAL_LEVERAGE + 1e-9:
                return False, "total_leverage_limit", ""

            # Verify formatted exact stop still respects [1%, 8%] and 3% risk limit.
            sign = 1.0 if action.side == "long" else -1.0
            fmt_px = getattr(self.client, "format_price", None)
            raw_stop = price * (1.0 - sign * (action.stop_pct / 100.0))
            fmt_stop = fmt_px(raw_stop, action.coin) if callable(fmt_px) else raw_stop
            actual_stop_pct = abs(price - fmt_stop) / price * 100.0
            if not (MIN_STOP_PCT - 1e-9 <= actual_stop_pct <= MAX_STOP_PCT + 1e-9):
                return False, "stop_out_of_range", ""
            risk_ok, _, _ = check_trade_risk(equity, actual_notional, actual_stop_pct)
            if not risk_ok:
                return False, "risk_per_trade_limit", ""

            pos = self._open_leg(sig, size)
            self._persist()
            if pos is not None and self._is_open(pos):
                return True, None, pos.trade_id
            return False, "order_failed", ""
        except Exception as exc:
            logger.exception("AI open failed for %s", action.coin)
            return False, f"open_error:{str(exc)[:100]}", ""
        finally:
            self._order_lock.release()

    def _ai_execute_close(self, action: CloseAction) -> Tuple[bool, Optional[str]]:
        with self.state._lock:
            pos = next((p for p in self.state.positions if p.coin == action.coin), None)
        if pos is None:
            return False, "no_open_position"
        try:
            msgs = asyncio.run(
                self.risk.close_positions([pos], "AI", f"ai_close:{action.reason[:60]}")
            )
            for m in msgs:
                self.state.add_log(m)
            self._persist()
            return (not self._is_open(pos)), (None if not self._is_open(pos) else "close_incomplete")
        except Exception as exc:
            logger.exception("AI close failed for %s", action.coin)
            return False, f"close_error:{str(exc)[:100]}"

    def _ai_execute_reduce(self, action: ReduceAction) -> Tuple[bool, Optional[str]]:
        with self.state._lock:
            pos = next((p for p in self.state.positions if p.coin == action.coin), None)
        if pos is None:
            return False, "no_open_position"
        try:
            ok, err = asyncio.run(
                self.risk.reduce_position(pos, action.percent, "AI", f"ai_reduce:{action.reason[:60]}")
            )
            self._persist()
            return ok, err
        except Exception as exc:
            logger.exception("AI reduce failed for %s", action.coin)
            return False, f"reduce_error:{str(exc)[:100]}"

    def _ai_execute_tighten_stop(self, action: TightenStopAction) -> Tuple[bool, Optional[str]]:
        with self.state._lock:
            pos = next((p for p in self.state.positions if p.coin == action.coin), None)
        if pos is None:
            return False, "no_open_position"
        try:
            ok, err = asyncio.run(
                self.risk.tighten_stop(pos, action.new_stop_price, reason=action.reason)
            )
            self._persist()
            return ok, err
        except Exception as exc:
            logger.exception("AI tighten_stop failed for %s", action.coin)
            return False, f"tighten_stop_error:{str(exc)[:100]}"

    @work(exclusive=True, thread=True, group="regime")
    def run_regime_detector(self):
        """Classify market regimes every REGIME_UPDATE_INTERVAL seconds."""
        self.state.add_log("[REGIME] Regime detector started")
        self._interruptible_sleep(10)

        while not self._shutting_down:
            try:
                asyncio.run(self.regime_detector.update(self.state))
                regimes = ", ".join(
                    f"{c}={r}" for c, r in list(self.state.regime.items())[:4]
                )
                if regimes:
                    self.state.add_log(f"[REGIME] {regimes}")
            except Exception as exc:
                self.state.add_log(f"[REGIME] Error: {exc}")
                logger.exception("Regime detector error")

            self._interruptible_sleep(config.REGIME_UPDATE_INTERVAL)

    # ------------------------------------------------------------------
    # Account sync & reconciliation
    # ------------------------------------------------------------------

    @work(exclusive=True, thread=True, group="account")
    def run_account_sync(self):
        """Keep tracked positions and equity in line with the exchange."""
        next_sync = 0.0
        while not self._shutting_down:
            try:
                if not self._last_sync or time.monotonic() >= next_sync:
                    next_sync = time.monotonic() + ACCOUNT_SYNC_INTERVAL
                    self._account_cycle()
                elif self.state.pending_entries:
                    with self._order_lock:
                        self._settle_pending_entries()
            except Exception as exc:
                self.state.add_log(f"[SYNC] ERROR: {exc}")
                logger.exception("Account sync error")
            self._interruptible_sleep(5)

    def _account_cycle(self) -> None:
        self.risk.roll_daily()
        with self._order_lock:
            # First, or the sync would take a filled entry for a foreign position.
            self._settle_pending_entries()
            synced = self._sync_positions()
        self._refresh_equity()
        # A pending entry must not be offered for adoption as well.
        if synced and self._reconcile_pending and not self.state.pending_entries:
            self._start_reconcile()

    def _settle_pending_entries(self) -> None:
        """Caller must hold _order_lock."""
        for entry in list(self.state.pending_entries):
            self._settle_entry(entry)

    def _sync_positions(self) -> bool:
        """Caller must hold _order_lock."""
        before = set(self.state.untracked_coins)
        try:
            messages = asyncio.run(self.risk.sync_with_exchange())
        except Exception as exc:
            self._log_failure(
                "sync",
                f"[SYNC] ERROR: could not sync with the exchange: {exc}"
                + ("" if self._last_sync else " — no entries until this succeeds"),
            )
            return False
        for msg in messages:
            self.state.add_log(msg)
        if not self._last_sync or "sync" in self._failing:
            self._failing.discard("sync")
            self.state.add_log("[SYNC] In sync with the exchange")
        self._last_sync = time.monotonic()
        # Pressed while the clock was ahead: it would refuse every entry until
        # real time caught up.
        self.state.killed_at = min(self.state.killed_at, time.time())

        offset = self.client.clock_offset
        if offset is not None and abs(offset) <= MAX_CLOCK_OFFSET:
            self._failing.discard("clock")
        else:
            self._log_failure(
                "clock",
                "[SYNC] ERROR: entries blocked: "
                + ("the exchange did not tell its time" if offset is None else
                   f"this computer's clock is {abs(offset):.0f}s "
                   f"{'ahead of' if offset > 0 else 'behind'} the exchange's — correct it"),
            )

        new = self.state.untracked_coins - before
        new -= {e.signal.coin for e in self.state.pending_entries}
        if new and not self._reconcile_pending:
            self.state.add_log(
                f"[SYNC] To adopt or close {', '.join(sorted(new))}, run "
                "`hyperagent setup` and answer yes to adopting positions."
            )
        notes = getattr(self.client, "catch_up_notes", None)
        if notes:
            for note in list(notes):
                self.state.add_log(note)
            notes.clear()
        self._record_client_funding()
        self._persist()
        return True

    def _record_client_funding(self) -> None:
        """Record any exchange-applied or abandoned funding events (paper mode)."""
        getter = getattr(self.client, "get_funding_events", None)
        if getter is not None:
            try:
                events = getter()
            except Exception:
                events = []
            for ev in events:
                self.recorder.record_funding_once(
                    str(ev["id"]),
                    coin=str(ev["coin"]),
                    usdc=float(ev["usdc"]),
                    funding_rate=float(ev.get("funding_rate", 0.0)),
                    price=float(ev.get("price", 0.0)),
                    size=float(ev.get("szi", 0.0)),
                    state=self.state,
                    timestamp=float(ev["time"]) / 1000.0,
                )
        abandoned_getter = getattr(self.client, "get_abandoned_funding_events", None)
        if abandoned_getter is not None:
            try:
                abandoned = abandoned_getter()
            except Exception:
                abandoned = []
            for ev in abandoned:
                self.recorder.record_funding_missing_once(
                    str(ev["id"]),
                    coin=str(ev["coin"]),
                    hour_ms=int(ev["hour_ms"]),
                    reason=str(ev.get("reason") or "missing"),
                    price=float(ev.get("oracle_px", 0.0)),
                    size=float(ev.get("szi", 0.0)),
                    state=self.state,
                    timestamp=float(ev["time"]) / 1000.0,
                )

    def _refresh_equity(self) -> None:
        """Update account value, peak drawdown limits, and the Analytics equity curve."""
        try:
            equity, available = asyncio.run(self.client.get_equity())
        except Exception as exc:
            # 0 means unknown: entries are blocked rather than sized blindly.
            self.state.account_value = 0.0
            self.state.available_margin = 0.0
            self.state.equity_updated = 0.0
            self._log_failure(
                "equity", f"[SYNC] ERROR: equity unknown, entries blocked: {exc}"
            )
            return
        self._failing.discard("equity")
        self.state.account_value = equity
        self.state.available_margin = available
        self.state.equity_updated = time.monotonic() if equity > 0 else 0.0
        self.state.equity_updated_wall = time.time() if equity > 0 else 0.0
        self.state.equity_history.append((time.time(), equity))
        if self.ai_trader is not None and equity > 0:
            self.ai_trader.ai_state.roll_day(self.ai_trader._now(), equity, equity_fresh=True)
            self.ai_trader.publish_status()

        transition, should_stop = self.risk.update_peak_drawdown()
        if transition:
            self.recorder.record(
                "limit_change",
                state=self.state,
                reason=transition,
                extra={
                    "peak_equity": self.state.peak_equity,
                    "drawdown_mode": self.state.drawdown_mode,
                    "drawdown_stopped": self.state.drawdown_stopped,
                },
            )
        self._persist()
        if should_stop:
            try:
                messages = asyncio.run(self.risk.stop_close_all())
                for msg in messages:
                    self.state.add_log(msg)
            except Exception as exc:
                self.state.add_log(f"[RISK] ERROR closing positions on drawdown stop: {exc}")
                logger.exception("Drawdown stop close error")
            self._persist()

    def _start_reconcile(self) -> None:
        """Ask the user about exchange positions we don't track.

        Only when they opted in via the wizard (step 2). The flag is one-shot:
        it is cleared once the question has been dealt with.
        """
        live = asyncio.run(self.client.get_open_positions())
        prices = asyncio.run(self.client.get_exchange_prices())
        # A tracked coin is "untracked" too when someone added to our position;
        # adopting it would track it twice.
        coins = (
            self.state.untracked_coins
            - self.state.reconciliation_ignored
            - {p.coin for p in self.state.positions}
        )
        unknown = [
            {
                "coin": coin,
                "side": "long" if live[coin]["szi"] > 0 else "short",
                "size": abs(live[coin]["szi"]),
                "entry_price": live[coin]["entry_px"],
                "current_price": prices.get(coin, 0),
            }
            for coin in sorted(coins & live.keys())
        ]
        self._reconcile_pending = False
        if not unknown:
            self.state.add_log("[RECONCILE] Clean start — no untracked positions.")
            self._clear_reconcile_flag()
            return

        self.state.add_log(
            f"[RECONCILE] Found {len(unknown)} untracked position(s): "
            + ", ".join(p["coin"] for p in unknown)
        )

        # On the UI thread, but without waiting for it: this worker also has to
        # keep settling entries and syncing.
        self.call_later(lambda: self.push_screen(
            ReconcileModal(unknown),
            lambda actions: self._apply_reconcile_actions(actions, unknown),
        ))

    def _clear_reconcile_flag(self) -> None:
        """Set HL_RECONCILE_ON_BOOT=0 so the next boot doesn't ask again."""
        path = config.ENV_FILE_PATH
        if path is None or not path.is_file():
            return
        try:
            save_config({"HL_RECONCILE_ON_BOOT": "0"}, path)
        except OSError as exc:
            logger.warning("Could not clear reconcile flag: %s", exc)

    @work(thread=True, group="reconcile")
    def _apply_reconcile_actions(
        self, actions: Optional[Dict[str, str]], positions: List[Dict]
    ) -> None:
        """Process the reconcile modal's verdict.

        A worker thread, because the modal callback runs on the UI event loop
        where asyncio.run() is an error.

        actions: {coin -> 'adopt' | 'ignore' | 'close'} or None on dismiss
        positions: the same list we passed into the modal
        """
        # Dismissed: treat all as Ignore (safest).
        actions = actions or {p["coin"]: "ignore" for p in positions}
        ignored = {c for c, a in actions.items() if a == "ignore"}
        if ignored:
            with self.state._lock:
                self.state.reconciliation_ignored |= ignored
            self.state.add_log(
                f"[RECONCILE] Ignoring {', '.join(sorted(ignored))} — "
                "not traded this session"
            )

        try:
            with self._order_lock:
                # The modal may have been open for a while: act on live data.
                live = asyncio.run(self.client.get_open_positions())
                prices = asyncio.run(self.client.get_exchange_prices())
                for coin, action in actions.items():
                    if action == "ignore":
                        continue
                    if coin not in live:
                        self.state.add_log(f"[RECONCILE] {coin} is already closed")
                    elif action == "adopt":
                        self._adopt_position(coin, live[coin], prices.get(coin, 0))
                    elif action == "close":
                        self._close_untracked(coin, abs(live[coin]["szi"]))
                self._sync_positions()
        except Exception as exc:
            self._reconcile_pending = True
            self.state.add_log(f"[RECONCILE] ERROR: {exc} — will ask again")
            logger.exception("Reconcile failed")
            return

        self._clear_reconcile_flag()
        self.state.add_log(
            "[RECONCILE] Done. Click 'Start Strategy' when ready."
        )

    def _adopt_position(self, coin: str, live: Dict, price: float) -> None:
        """Track an exchange position we didn't open, with native stops."""
        if price <= 0:
            self.state.add_log(f"[RECONCILE] ERROR: no price for {coin}, not adopted")
            return
        is_long = live["szi"] > 0
        entry_price = live["entry_px"]

        # Synthesize a minimal Signal — we don't know the original strategy,
        # so tag it 'adopted' so attribution keeps it separate.
        adopted_signal = Signal(
            coin=coin,
            direction="LONG" if is_long else "SHORT",
            strategy="adopted",
            score=0.0,
            confidence="MEDIUM",
            reason="Adopted at startup via reconciliation",
        )

        # Global defaults: the original strategy context is lost. The price may
        # already be past a stop or target measured from the entry; measure from
        # the current price then, or adopting would close the position at once.
        low, high = min(entry_price, price), max(entry_price, price)
        if is_long:
            sl_price = low * (1 - config.INITIAL_STOP_PCT)
            tp_price = high * (1 + config.TAKE_PROFIT_PCT)
            trail_price = price * (1 - config.TRAILING_STOP_PCT)
        else:
            sl_price = high * (1 + config.INITIAL_STOP_PCT)
            tp_price = low * (1 - config.TAKE_PROFIT_PCT)
            trail_price = price * (1 + config.TRAILING_STOP_PCT)

        position = ActivePosition(
            coin=coin,
            side="long" if is_long else "short",
            entry_price=entry_price,
            current_price=price,
            size=abs(live["szi"]),
            stop_loss_price=sl_price,
            take_profit_price=tp_price,
            trailing_stop_price=trail_price,
            high_water_mark=price,
            signal=adopted_signal,
            entry_time=time.time() - (self.client.clock_offset or 0.0),
        )
        if self._track_and_protect(position):
            self.state.add_log(
                f"[RECONCILE] Adopted {coin} {position.side.upper()} "
                f"size={position.size} entry=${entry_price:,.6g} "
                f"stop=${sl_price:,.6g} trail=${trail_price:,.6g}"
            )

    def _close_untracked(self, coin: str, size: float) -> None:
        """Market-close an untracked HL position. No TradeRecord — we don't
        know the original strategy context, so attribution would be wrong."""
        try:
            result = asyncio.run(self.client.close_position(coin))
            if result.success or result.already_flat:
                self.state.add_log(
                    f"[RECONCILE] Closed {coin} size={result.executed_size} "
                    f"@ ${result.executed_price:,.6g}"
                )
                # Whatever may still be open keeps its stops.
                if result.executed_size >= size - 1e-9:
                    asyncio.run(self.client.cancel_all_orders(coin))
            else:
                self.state.add_log(
                    f"[RECONCILE] Close failed for {coin}: {result.error_message}"
                )
        except Exception as exc:
            self.state.add_log(f"[RECONCILE] Close error for {coin}: {exc}")
            logger.exception("Reconcile close failed for %s", coin)

    # ------------------------------------------------------------------
    # Handle messages from child screens
    # ------------------------------------------------------------------

    def on_strategy_config_screen_strategy_changed(
        self, event: StrategyConfigScreen.StrategyChanged
    ):
        """React to strategy selection changes."""
        self.state.add_log(
            f"[STRATEGY] Switched to: {event.strategy}"
        )
        if self.state.is_running and event.strategy not in config.ENABLED_STRATEGIES:
            self.state.is_running = False
            self.state.status_message = "Stopped"
        # Invalidate the old strategy's tick record so the dashboard shows
        # "awaiting first scan" instead of a stale tick from the previous
        # strategy (which would display the wrong strategy name and gate
        # counts until the new strategy's first loop completes).
        self.state.last_tick = None
        self.state.last_tick_time = 0.0
        # Reset coaching bookkeeping so any stale suggestions from the
        # outgoing strategy don't bleed into the new one's renderers.
        self._reset_coaching_state()

    def on_strategy_config_screen_strategy_toggled(
        self, event: StrategyConfigScreen.StrategyToggled
    ):
        """React to Start/Stop button."""
        if event.running:
            self.state.add_log("[STRATEGY] Agent started by user")
            if self.ai_trader is not None:
                self.ai_trader.notify_started()
        else:
            self.state.add_log("[STRATEGY] Agent stopped by user")
            if self.ai_trader is not None:
                self.ai_trader.notify_stopped()
        # Both transitions reset coaching — on Start we want a fresh
        # streak counter; on Stop we want the badge/panels to clear.
        self._reset_coaching_state()

    def _reset_coaching_state(self) -> None:
        """Clear the stale-tick counter + suggestion surfaces.

        Called on strategy switch, Start, and Stop. Keeping it in one
        helper prevents any call site from forgetting one of the fields
        and leaving a ghost badge or half-cleared panel.
        """
        self.state.silent_tick_count = 0
        self.state.active_suggestions = []
        self.state.active_alternatives = []
        self._silent_hint_last_emitted_at = 0.0
        # Also clear the tab badge immediately — a reset should feel
        # snappy, not wait one refresh cycle.
        try:
            self._update_strategy_tab_badge()
        except Exception:
            pass

    # Base label for the Strategy tab — kept as a constant so we can
    # repeatedly toggle the badge without accumulating bullets
    # ("Strategy • • • ...") as refresh cycles run.
    _STRATEGY_TAB_BASE_LABEL = "Strategy"
    _STRATEGY_TAB_BADGE_LABEL = "Strategy •"

    def _update_strategy_tab_badge(self) -> None:
        """Mutate the Strategy tab's label to show/hide an amber bullet.

        Badge visible ⇔ state has active coaching (param suggestions OR
        alternative-strategy hint). Falls back silently on any Textual
        internal change — we don't want a UI-only feature to crash the
        worker flow.
        """
        try:
            from textual.widgets._tabs import Tab
            tabs = self.query_one(TabbedContent)
            tab_widget = tabs.get_tab("tab-strategy")
            if not isinstance(tab_widget, Tab):
                return

            has_coaching = bool(
                self.state.active_strategy in config.ENABLED_STRATEGIES
                and (
                    self.state.active_suggestions
                    or self.state.active_alternatives
                )
            )
            desired = (
                self._STRATEGY_TAB_BADGE_LABEL
                if has_coaching
                else self._STRATEGY_TAB_BASE_LABEL
            )

            # `label` is a reactive Content-or-str; compare by stringified
            # form to avoid unnecessary churn (which would trigger tab
            # re-renders each refresh).
            if str(tab_widget.label) != desired:
                tab_widget.label = desired
        except Exception:
            # Tabs widget not mounted yet, or Textual API changed — the
            # badge is cosmetic, never fatal.
            pass


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------

def _config_is_complete() -> bool:
    """True iff config has the minimum required fields for live trading.

    We treat "no agent key" as "run the wizard". HL_MAIN_ADDRESS is
    recommended but optional — single-key mode still works for legacy
    setups (see core/client.py).

    Also rejects a present-but-malformed key: a hand-edited .env with a
    truncated / garbled key would otherwise pass this check and crash at
    the first signing attempt with a cryptic eth_account error.
    """
    from hyperagent.onboarding.validators import is_valid_private_key
    return bool(config.HL_AGENT_PRIVATE_KEY) and is_valid_private_key(
        config.HL_AGENT_PRIVATE_KEY
    )


def _run_setup_flow(force: bool = False) -> None:
    """Launch the CLI wizard. Writes the active .env file on success.

    force=True → always run (used by `hyperagent setup`), pre-filling with
    existing values.
    force=False → run only when config is incomplete.
    """
    from hyperagent.onboarding.wizard import (
        run_wizard, load_existing, active_config_path,
    )

    if not force and _config_is_complete():
        return

    existing_path = active_config_path()
    existing = load_existing(existing_path) if force else {}

    try:
        cfg = run_wizard(existing=existing)
    except (KeyboardInterrupt, EOFError):
        # User cancelled — nothing saved. Exit cleanly so we don't drop
        # into the TUI with a half-configured state.
        print("\nSetup cancelled.")
        raise SystemExit(1)

    path = save_config(cfg, existing_path)
    print(f"\nSaved to {path} (chmod 600).")

    # Reload env vars into the current process so the TUI sees the new
    # config without requiring a restart.
    for k, v in cfg.items():
        import os as _os
        _os.environ[k] = v
    # Reload config module so its os.getenv(...) calls see the new values.
    import importlib
    importlib.reload(config)


def _confirm_cli(prompt: str) -> bool:
    """Explicit opt-in confirmation (default No) for destructive/risk CLI commands."""
    try:
        answer = input(f"{prompt} [y/N] > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("y", "yes")


def _cmd_report() -> None:
    report = generate_report()
    print(format_report(report))
    if report.agrees_to_cent is False:
        raise SystemExit(1)


def _cmd_ai_check(do_call: bool = False) -> None:
    """Build real AI trader input, report size & max cost; optionally run one dry-run call."""
    import json as _json
    import shutil as _shutil
    import tempfile as _tempfile

    try:
        validate_paper_mode(config.MODE)
    except ValueError as exc:
        print(str(exc))
        raise SystemExit(1)

    sf = state_path()
    af = paper_account_path(sf)
    state = AgentState(mode="paper")
    load_state(state, sf)

    # Use a temporary copy of paper-account.json so `ai-check` NEVER modifies
    # the real paper account or trades anything.
    with _tempfile.TemporaryDirectory(prefix="hyperagent-ai-check-") as td:
        tmp_acct = Path(td) / "paper-account.json"
        if af.is_file():
            _shutil.copy2(af, tmp_acct)
        with PaperClient(account_path=tmp_acct) as client:
            recorder = DecisionRecorder(mode="paper", state_file=sf)
            risk = RiskManager(client, state, recorder=recorder)
            candles = CandleCache(client.info)
            trader = AITrader(
                client=client,
                state=state,
                risk=risk,
                candle_cache=candles,
                recorder=recorder,
                state_file=sf,
                mode="paper",
                read_only_state=True,
            )
            preview = trader.dry_run_check(do_call=False, refresh_market_data=True)
            if not preview.get("ok"):
                print(f"AI check cannot build valid input: {preview.get('skip_reason')}")
                raise SystemExit(1)

            print("AI Trader Input Check (PAPER mode)")
            print(f"  Prompt version:   {preview['prompt_version']}")
            print(f"  Model / Effort:   {preview['model']} / {preview['effort']} (max_tokens={preview['max_tokens']})")
            print(
                f"  Input size:       {preview['input_chars']:,} chars "
                f"({preview['input_bytes']:,} bytes) | est. ~{preview['estimated_input_tokens']:,} tokens"
            )
            print(
                f"  Timing:           build={preview['build_duration_sec']:.2f}s | "
                f"price_to_ready={preview['price_to_ready_sec']:.2f}s"
            )
            print(f"  Max call cost:    ${preview['worst_case_cost_usd']:.4f} (input + full max_tokens)")
            print(
                f"  API spend so far: today=${preview['spend_today_usd']:.4f} | "
                f"month=${preview['spend_month_usd']:.4f} | "
                f"budget_ok={'YES' if preview['budget_ok'] else 'NO (' + str(preview['budget_reason']) + ')'}"
            )
            print("")
            print("--- INPUT ---")
            print(preview["user_message"])
            print("--- END INPUT ---")

            if not do_call:
                print("\nDry inspection only: no Claude API call was made and no trades were placed.")
                return

            if not preview["budget_ok"]:
                print(f"\nBlocked by spending limit: {preview['budget_reason']}")
                raise SystemExit(1)

            if not _confirm_cli(
                f"Make ONE real {preview['model']} API call (max cost ${preview['worst_case_cost_usd']:.4f}, NO trades placed)?"
            ):
                print("Cancelled. No API call made.")
                return

            result = trader.dry_run_check(do_call=True, refresh_market_data=True)
            meta = result.get("call_meta") or {}
            print("\n--- CLAUDE RESPONSE ---")
            print(f"  Request ID:  {meta.get('request_id')}")
            print(f"  Stop reason: {meta.get('stop_reason')}")
            print(f"  Valid:       {result.get('valid')}")
            if meta.get("error"):
                print(f"  Error:       {meta.get('error')}")
            print(f"  Cost USD:    ${meta.get('cost_usd', 0.0):.4f}")
            print(f"  Tokens:      {meta.get('tokens')}")
            print(_json.dumps(meta.get("raw_answer"), indent=2))
            print("\n--- SIMULATED ACTION OUTCOMES (NO TRADES PLACED) ---")
            sims = result.get("simulated_decisions") or []
            if not sims:
                print("  (no actions)")
            for item in sims:
                act = item["action"]
                verdict = "WOULD EXECUTE" if item["accepted"] else f"WOULD REFUSE ({item['reason']})"
                print(f"  - {act.get('type')} {act.get('coin')}: {verdict}")


def _cmd_resume() -> None:
    instance_lock = lock_state()
    if instance_lock is None:
        print(
            f"HyperAgent is already running with {state_path()}.\n"
            "Quit the running instance before running `hyperagent resume`."
        )
        raise SystemExit(1)
    try:
        state = AgentState(mode=config.MODE)
        if not load_state(state) or not state.drawdown_stopped:
            print("30% drawdown stop is not active — nothing to resume.")
            return

        print(
            f"30% peak drawdown stop is active ({config.MODE} mode, "
            f"previous peak: ${state.peak_equity:,.2f})."
        )
        if not _confirm_cli("Confirm reset of peak equity to current equity and resume entries?"):
            print("Cancelled. Entries remain stopped.")
            raise SystemExit(1)

        current_equity = 0.0
        if config.MODE == "paper":
            acct_lock = lock_state(paper_account_path())
            if acct_lock is None:
                print(f"Paper account {paper_account_path()} is locked by another process.")
                raise SystemExit(1)
            try:
                with PaperClient(account_lock=acct_lock) as pc:
                    try:
                        current_equity, _ = asyncio.run(pc.get_equity())
                    except Exception:
                        current_equity = pc._cash
            finally:
                acct_lock.close()
        elif _config_is_complete():
            try:
                client = HyperLiquidClient(testnet=True)
                current_equity, _ = asyncio.run(client.get_equity())
            except Exception as exc:
                print(f"Could not read live equity ({exc}); peak will reset on next sync.")
                current_equity = 0.0

        state.drawdown_stopped = False
        state.drawdown_stopped_at = 0.0
        state.drawdown_mode = "normal"
        state.peak_equity = current_equity if current_equity > 0 else 0.0
        save_state(state)

        recorder = DecisionRecorder(mode=config.MODE)
        recorder.record(
            "limit_change",
            state=state,
            reason="manual_resume",
            equity=current_equity if current_equity > 0 else None,
            extra={"peak_equity": state.peak_equity, "drawdown_stopped": False},
        )
        if state.peak_equity > 0:
            print(f"Resumed. Peak equity set to ${state.peak_equity:,.2f}.")
        else:
            print("Resumed. Peak equity will be set to current equity on the next sync.")
    finally:
        instance_lock.close()


def _cmd_paper_reset() -> None:
    import os as _os
    import shutil

    override = _os.environ.get("HYPERAGENT_STATE_FILE")
    p_state = (
        Path(override).expanduser()
        if override
        else Path.home() / ".config" / "hyperagent" / "state-paper.json"
    )
    p_acct = paper_account_path(p_state)

    s_lock = lock_state(p_state)
    if s_lock is None:
        print(f"Cannot reset: {p_state} is locked by a running process.")
        raise SystemExit(1)
    a_lock = lock_state(p_acct)
    if a_lock is None:
        s_lock.close()
        print(f"Cannot reset: {p_acct} is locked by a running process.")
        raise SystemExit(1)

    try:
        # The AI's memory belongs to the old account. Its spending does not: the
        # API budget keeps counting.
        candidates = [p for p in (p_state, p_acct, ai_state_path(p_state)) if p.is_file()]
        candidates += list_record_files("paper", state_file=p_state)
        if not candidates:
            print("No paper trading files found to archive.")
            return

        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        archive_dir = p_state.parent / f"paper-archive-{stamp}"
        suffix = 1
        while archive_dir.exists():
            archive_dir = p_state.parent / f"paper-archive-{stamp}-{suffix}"
            suffix += 1

        print("Paper trading files to archive (nothing will be deleted):")
        for f in candidates:
            print(f"  - {f}")
        print(f"Archive directory: {archive_dir}")
        if not _confirm_cli("Archive these paper trading files and start fresh on next run?"):
            print("Cancelled.")
            raise SystemExit(1)

        archive_dir.mkdir(parents=True, exist_ok=True)
        for f in candidates:
            shutil.move(str(f), str(archive_dir / f.name))
        print(
            f"Archived {len(candidates)} file(s) to {archive_dir}.\n"
            f"Next paper launch will start with HYPERAGENT_PAPER_BALANCE "
            f"(${config.PAPER_BALANCE:,.2f})."
        )
    finally:
        a_lock.close()
        s_lock.close()


def main() -> None:
    """Console-script entry point (`hyperagent` command)."""
    import sys

    try:
        config.validate_mode()
    except ValueError as exc:
        print(str(exc))
        raise SystemExit(1)

    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "report":
        _cmd_report()
        return
    if cmd == "resume":
        _cmd_resume()
        return
    if cmd == "paper-reset":
        _cmd_paper_reset()
        return
    if cmd == "ai-check":
        _cmd_ai_check(do_call="--call" in sys.argv[2:])
        return

    # Held until the process ends. Before the wizard, which edits the
    # configuration a running instance uses.
    instance_lock = lock_state()
    if instance_lock is None:
        print(
            f"HyperAgent is already running with {state_path()}.\n"
            "Two instances would trade the same account and overwrite each "
            "other's state. Quit the other one first."
        )
        raise SystemExit(1)

    paper_lock: Optional[IO] = None
    if config.MODE == "paper":
        paper_lock = lock_state(paper_account_path())
        if paper_lock is None:
            instance_lock.close()
            print(
                f"Another process is already using paper account {paper_account_path()}.\n"
                "Two processes cannot share one paper account. Quit the other one first."
            )
            raise SystemExit(1)

    # To a file: log lines on stderr would be drawn over the TUI.
    log_path = state_path().with_name("hyperagent.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=1)],
    )

    if config.MODE == "paper":
        if cmd == "setup":
            print("Paper mode requires no private key and no setup wizard.")
        app = HyperAgentApp(paper_lock=paper_lock)
    else:
        # Subcommand dispatch for testnet mode.
        if cmd == "setup":
            _run_setup_flow(force=True)
            # After a manual `setup` run, fall through and launch the TUI so
            # the user doesn't have to type `hyperagent` a second time.
        else:
            _run_setup_flow(force=False)

        if not _config_is_complete():
            # Either the key is missing or it's malformed (hand-edited .env).
            # Tell the user which, so a truncated-key copy-paste doesn't loop
            # them through the wizard with no explanation of what went wrong.
            if not config.HL_AGENT_PRIVATE_KEY:
                print("No agent wallet configured. Run `hyperagent setup` to set one up.")
            else:
                print(
                    "HL_AGENT_PRIVATE_KEY is malformed (expected 0x + 64 hex chars). "
                    "Run `hyperagent setup` to regenerate."
                )
            raise SystemExit(1)

        app = HyperAgentApp()

    try:
        app.run()  # returns after the worker threads have finished
    finally:
        app._persist()
        if paper_lock is not None:
            paper_lock.close()
        instance_lock.close()
        if app.state.positions:
            print(
                "HyperAgent stopped with open positions: "
                + ", ".join(f"{p.coin} {p.side}" for p in app.state.positions)
                + "\nTrailing stops and strategy exits are OFF. Only the native "
                "stop orders on the exchange protect them until you restart."
            )
        for entry in app.state.pending_entries:
            print(
                f"WARNING: the outcome of the {entry.signal.coin} entry order is unknown. "
                "If it filled, that position has NO stop until you restart."
            )


if __name__ == "__main__":
    main()
