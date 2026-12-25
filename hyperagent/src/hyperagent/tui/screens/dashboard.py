"""
Main dashboard screen — a Container placed inside a TabPane.

Layout (using Textual containers, no CSS grid):
  Row 0: StatusBar (strategy / status / account / daily PnL)
  Row 1: StrategyTickPanel (last tick timing + gate summary)
  Row 2: MarketTicker (full width)
  Row 3: Positions (left) | Log (right)
"""

import time

from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Static, RichLog
from rich.text import Text

from hyperagent import config
from hyperagent.core.state import AgentState
from hyperagent.tui.render import guarded
from hyperagent.tui.widgets.market_ticker import MarketTicker
from hyperagent.tui.widgets.positions_panel import PositionsPanel


# Human-friendly labels for the strategy keys in app.py's self.strategies.
# Kept here (not on the strategy class) because the status bar is the only
# consumer and we don't want to couple strategy internals to display text.
_STRATEGY_LABELS = {
    "trend_follower": "Trend Follower",
    "momentum": "Momentum",
    "funding_carry": "Funding Carry",
    "volatility_breakout": "Volatility Breakout",
    "pairs_reversion": "Pairs Reversion",
    "ai_trader": "AI Trader",
}


class StatusBar(Static):
    """One-line dashboard header: strategy, run state, account, daily PnL.

    Refreshes from AgentState every DASHBOARD_REFRESH_RATE. Intentionally
    compact — it's the first thing a user looks at to answer "is this
    thing working right now?" without parsing the log.
    """

    def __init__(self, **kwargs):
        super().__init__("", id="status-bar", **kwargs)

    def update_status(self, state: AgentState):
        output = Text()

        if getattr(state, "mode", "testnet") == "paper":
            output.append(" PAPER ", style="bold black on #d29922")
            output.append("  ", style="dim")

        strategy_label = _STRATEGY_LABELS.get(
            state.active_strategy, state.active_strategy
        )
        output.append("Strategy: ", style="dim")
        output.append(strategy_label, style="bold white")
        output.append("  •  ", style="dim")

        # Status: STOPPED (30% DD) / REDUCE-ONLY / DISABLED / RUNNING / IDLE.
        output.append("Status: ", style="dim")
        if getattr(state, "drawdown_stopped", False):
            output.append("STOPPED (30% DD)", style="bold #f85149")
        elif getattr(state, "drawdown_mode", "normal") == "reduce_only":
            output.append("REDUCE-ONLY (15% DD)", style="bold #d29922")
        elif state.active_strategy not in config.ENABLED_STRATEGIES:
            output.append("DISABLED", style="bold #8b949e")
        elif state.is_running:
            output.append("RUNNING", style="bold #3fb950")
        else:
            output.append("IDLE", style="bold #d29922")
        output.append("  •  ", style="dim")

        # Account — in paper mode show Start and Balance explicitly.
        if getattr(state, "mode", "testnet") == "paper":
            output.append("Start: ", style="dim")
            output.append(f"${state.paper_starting_balance:,.2f}", style="white")
            output.append("  •  ", style="dim")
            output.append("Balance: ", style="dim")
        else:
            output.append("Account: ", style="dim")
        if state.account_value > 0:
            output.append(
                f"${state.account_value:,.2f}", style="bold white"
            )
        else:
            output.append("—", style="dim")
        output.append("  •  ", style="dim")

        # Daily PnL — green when positive, red when negative, dim at zero.
        output.append("Daily PnL: ", style="dim")
        if state.daily_pnl > 0:
            output.append(f"+${state.daily_pnl:,.2f}", style="bold #3fb950")
        elif state.daily_pnl < 0:
            output.append(
                f"-${abs(state.daily_pnl):,.2f}", style="bold #f85149"
            )
        else:
            output.append("$0.00", style="dim")

        self.update(output)


class StrategyTickPanel(Static):
    """Compact one-liner showing the latest strategy tick.

    This is the user's answer to "is my strategy actually running, and
    why hasn't it fired a signal?". Reads state.last_tick (atomically
    written by the strategy worker after each generate_signal call)
    and renders:

      - last tick age (e.g. "3s ago")
      - strategy name + tick duration
      - outcome: SIGNAL fired, BLOCKED with reason, or "no signal" with
        gate rejection summary
      - next tick countdown (poll interval minus last tick age)

    Kept to one visual line so it doesn't crowd the dashboard.
    """

    def __init__(self, **kwargs):
        super().__init__("", id="strategy-tick-panel", **kwargs)

    def update_tick(self, state: AgentState):
        if state.active_strategy == "ai_trader":
            self._update_ai_tick(state)
            return

        output = Text()
        output.append("Tick: ", style="dim")

        if state.active_strategy not in config.ENABLED_STRATEGIES:
            output.append("disabled", style="dim")
            output.append(
                "  — entries off by default (set HYPERAGENT_ENABLED_STRATEGIES to test)",
                style="dim",
            )
            self.update(output)
            return

        if not state.is_running:
            output.append("stopped", style="dim")
            output.append("  — hit Start on the Strategy tab to begin", style="dim")
            self.update(output)
            return

        tick = state.last_tick
        if tick is None or state.last_tick_time <= 0:
            output.append(
                "awaiting first scan…",
                style="#d29922",
            )
            output.append(
                "  (data warmup ~15s)",
                style="dim",
            )
            self.update(output)
            return

        now = time.time()
        age = now - state.last_tick_time
        # Color the age: fresh = green, stale = yellow, very stale = red.
        # The strategy loop sleeps STRATEGY_POLL_INTERVAL between ticks,
        # so age > 2× interval means the loop is stuck or crunching.
        if age < config.STRATEGY_POLL_INTERVAL + 5:
            age_style = "#3fb950"
        elif age < config.STRATEGY_POLL_INTERVAL * 2:
            age_style = "#d29922"
        else:
            age_style = "#f85149"
        output.append(f"{age:.0f}s ago", style=age_style)
        output.append("  •  ", style="dim")

        output.append(f"{tick.elapsed_ms}ms", style="white")
        output.append("  •  ", style="dim")

        # Outcome summary — SIGNAL wins the color war, then blocker, then
        # the gate rejection dump as a plain dim line.
        if tick.signal_fired:
            output.append(
                f"SIGNAL {tick.signal_direction} {tick.signal_coin} "
                f"score={tick.signal_score:.0f}",
                style="bold #3fb950",
            )
        elif tick.blocker:
            # Bold amber badge for in-flight waits (bar-close gate, funding
            # settlement window). User should read this as "strategy is
            # working correctly, just paused for a known reason" — not an
            # error. The ETA text inside tick.blocker tells them how long.
            output.append(f"WAITING: {tick.blocker}", style="bold #d29922")
        else:
            # Compact no-signal readout. Show "closest miss" when available
            # so users see progress instead of a blank "no signal". Its score
            # only ranks candidates: the scale differs per strategy.
            output.append("no signal", style="dim")
            if tick.top_candidate_coin:
                output.append(
                    f", closest: {tick.top_candidate_coin} "
                    f"{tick.top_candidate_detail}",
                    style="dim",
                )
            # Show up to 3 most-common gate rejections — full list is in
            # the log. Keeping this panel to one line.
            if tick.gate_rejections:
                top_gates = sorted(
                    tick.gate_rejections.items(), key=lambda kv: -kv[1]
                )[:3]
                output.append("  [", style="dim")
                output.append(
                    ", ".join(f"{k}:{v}" for k, v in top_gates),
                    style="dim italic",
                )
                output.append("]", style="dim")

        # Inline coaching line — shown when the strategy has been silent
        # long enough for the worker to populate state.active_suggestions.
        # Dashboard-tab users never visit Strategy until they know they
        # should; this 2nd line is that nudge.
        top_suggestion = None
        for s in state.active_suggestions:
            if s.config_key is not None:
                top_suggestion = s
                break
        if top_suggestion is not None:
            output.append("\n", style="dim")
            output.append("↳ ", style="#d29922")
            output.append("Looser gate: ", style="bold #d29922")
            output.append(top_suggestion.label, style="bold white")
            output.append(f"  {top_suggestion.current_display}", style="dim")
            output.append(
                f" → {top_suggestion.suggested_display}"
                "  more, lower-quality signals; not validated  (s: details)",
                style="dim",
            )
        elif state.active_alternatives:
            # No tunable suggestion (e.g. all info rows) but we DO have an
            # alt-strategy hint — show that instead so the line isn't wasted.
            output.append("\n", style="dim")
            output.append("↳ ", style="#a371f7")
            output.append(state.active_alternatives[0], style="#a371f7")

        self.update(output)

    def _update_ai_tick(self, state: AgentState) -> None:
        """Compact AI Trader status row in the existing dashboard style."""
        output = Text()
        output.append("AI: ", style="dim")

        if getattr(state, "mode", "testnet") != "paper":
            output.append("PAPER MODE ONLY", style="bold #f85149")
            output.append("  — set HYPERAGENT_MODE=paper to run ai_trader", style="dim")
            self.update(output)
            return

        if "ai_trader" not in config.ENABLED_STRATEGIES:
            output.append("disabled", style="dim")
            output.append(
                "  — set HYPERAGENT_MODE=paper HYPERAGENT_ENABLED_STRATEGIES=ai_trader",
                style="dim",
            )
            self.update(output)
            return

        info = state.ai_status or {}
        now = time.time()

        last_ts = float(info.get("last_decision_time") or 0.0)
        last_summary = str(info.get("last_decision_summary") or "")
        if info.get("calling_now"):
            output.append("calling Claude…", style="bold #d29922")
        elif last_ts > 0:
            age_min = max(0, int((now - last_ts) // 60))
            age_str = f"{int(max(0, now - last_ts))}s ago" if age_min < 1 else f"{age_min}m ago"
            output.append(f"last {age_str}", style="white")
            if last_summary:
                output.append(f" ({last_summary[:55]})", style="dim")
        else:
            output.append("no decision yet", style="dim")

        output.append("  •  ", style="dim")

        next_ts = float(info.get("next_call_time") or 0.0)
        if not state.is_running:
            output.append("next: stopped", style="dim")
        elif next_ts > 0:
            rem_min = max(0, int((next_ts - now + 59) // 60))
            next_utc = time.strftime("%H:%MZ", time.gmtime(next_ts))
            output.append(f"next {next_utc} ({rem_min}m)", style="white")
        else:
            output.append("next: —", style="dim")

        output.append("  •  ", style="dim")

        spend_day = float(info.get("spend_today_usd") or 0.0)
        budget_day = float(info.get("daily_budget_usd") or 3.0)
        spend_mo = float(info.get("spend_month_usd") or 0.0)
        budget_mo = float(info.get("monthly_budget_usd") or 90.0)
        output.append("API: ", style="dim")
        output.append(
            f"${spend_day:.2f}/${budget_day:.0f}d  ${spend_mo:.2f}/${budget_mo:.0f}m",
            style="white",
        )

        output.append("  •  ", style="dim")

        trades_today = int(info.get("trades_today") or 0)
        max_trades = int(info.get("max_trades_per_day") or 6)
        output.append(f"Trades: {trades_today}/{max_trades}", style="white")

        output.append("  •  ", style="dim")

        if info.get("paused"):
            reason = str(info.get("pause_reason") or "paused")
            output.append(f"PAUSED ({reason})", style="bold #f85149")
        elif state.is_running:
            output.append("ACTIVE", style="bold #3fb950")
        else:
            output.append("IDLE", style="bold #d29922")

        self.update(output)


class LogPanel(RichLog):

    def __init__(self, **kwargs):
        super().__init__(id="log-panel", auto_scroll=True, wrap=True, min_width=0, max_lines=500, **kwargs)
        self._seen_total = 0
        self._wrap_width = None

    def update_log(self, state: AgentState):
        with state._lock:
            lines = list(state.log_lines)
            total = state.log_total
        unseen = min(total - self._seen_total, len(lines))
        new_lines = lines[len(lines) - unseen:]
        self._seen_total = total
        # A hidden tab has zero width; wrapping to that would lose the text.
        self._wrap_width = self.scrollable_content_region.width or self._wrap_width

        for line in new_lines:
            styled = Text()
            if "[STOP-LOSS" in line or "ERROR" in line:
                styled.append(line, style="#f85149")
            elif "[RISK]" in line:
                styled.append(line, style="#d29922")
            elif "[SIGNAL]" in line or "[TRADE]" in line:
                styled.append(line, style="#3fb950")
            elif "[TICK" in line:
                # Heartbeat lines — subtle cyan so they're visible as
                # progress but don't dominate the log like signals/trades.
                styled.append(line, style="#58a6ff dim")
            else:
                styled.append(line, style="dim")
            self.write(styled, width=self._wrap_width)


class DashboardScreen(Container):

    def __init__(self, state: AgentState, **kwargs):
        super().__init__(id="dashboard-container", **kwargs)
        self.state = state

    def compose(self):
        yield StatusBar()
        yield StrategyTickPanel()
        yield MarketTicker()
        with Horizontal(id="dashboard-row3"):
            with VerticalScroll(id="positions-scroll"):
                yield PositionsPanel()
            yield LogPanel()

    def refresh_data(self, state: AgentState):
        self.state = state
        for name, refresh, arg in (
            ("status bar", self.query_one(StatusBar).update_status, state),
            ("tick panel", self.query_one(StrategyTickPanel).update_tick, state),
            ("market ticker", self.query_one(MarketTicker).update_prices, state.prices),
            ("positions panel", self.query_one(PositionsPanel).update_positions, state),
            ("log panel", self.query_one(LogPanel).update_log, state),
        ):
            guarded(state, name, refresh, arg)

    def flash_stop_loss(self):
        self.query_one(PositionsPanel).trigger_stop_loss_flash()
