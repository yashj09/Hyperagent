"""
Strategy configuration screen.

Allows the user to:
  - Select a strategy from the improved set
  - View strategy parameters in a DataTable
  - EDIT any parameter inline (click a row -> modal -> save mutates config)
  - Start or stop the active strategy

The parameter display is driven by tui/param_schema.py, which also
handles validation + format/parse so the same schema defines both the
read-only display and the edit dialog.

Mutations to `config` module globals take effect on the NEXT call to
`strategy.generate_signal(...)` because strategies read `config.X`
every iteration (module attribute lookup, not captured at init).
"""

from __future__ import annotations

from typing import Any, Optional

from textual.containers import Container, Horizontal, Vertical
from textual.widgets import Static, Select, Switch, Button, DataTable, Label
from textual.message import Message
from rich.text import Text

from hyperagent.core.state import AgentState
from hyperagent.tui.param_schema import ParamSpec, check_invariants, get_specs_for
from hyperagent.tui.render import paper_banner
from hyperagent.tui.screens.edit_param_modal import EditParamModal
from hyperagent import config


STRATEGY_DESCRIPTIONS = {
    "trend_follower": (
        "Trend Follower\n"
        "Confirms a trend with ADX, takes direction from +DI/-DI and a fast/slow "
        "EMA pair, and enters when price is close to the fast EMA. Stops and "
        "target scale with ATR."
    ),
    "momentum": (
        "Momentum (Weighted Scoring)\n"
        "Scores RSI, MACD, EMA crossover, Bollinger %B, volume-weighted momentum "
        "and the higher-timeframe trend. Skips ranging markets and low ADX, and "
        "trades when the score reaches the Score Threshold below."
    ),
    "funding_carry": (
        "Funding Rate Carry\n"
        "Takes the side that receives hourly funding when the rate is above the "
        "threshold, unless price is trending against that side. The position is "
        "not hedged: a price move can cost far more than the funding earned."
    ),
    "volatility_breakout": (
        "Volatility Squeeze Breakout\n"
        "Finds a squeeze (Bollinger Bands inside the Keltner Channel), then trades "
        "a candle that moves a multiple of ATR on above-average volume. A "
        "follow-through candle raises the score."
    ),
    "pairs_reversion": (
        "Pairs Mean Reversion\n"
        "Trades the spread between BTC/ETH and SOL/AVAX: long one leg, short the "
        "other when the z-score is stretched, closing when it reverts or stretches "
        "further to the stop. Reduces market exposure but does not remove it."
    ),
    "ai_trader": (
        "AI Trader (Paper Only — Experimental)\n"
        "Claude reviews market data, open plans, past lessons and recent refusals on a "
        "fixed hourly schedule and returns structured actions. Every guardrail shown "
        "below is enforced in code and cannot be changed here or by the model."
    ),
}


class StrategyConfigScreen(Container):
    """Interactive strategy configuration panel with editable params."""

    class StrategyChanged(Message):
        def __init__(self, strategy: str):
            super().__init__()
            self.strategy = strategy

    class StrategyToggled(Message):
        def __init__(self, running: bool):
            super().__init__()
            self.running = running

    class ParamChanged(Message):
        """Emitted after a parameter edit is applied to config."""

        def __init__(self, config_key: str, old_value: Any, new_value: Any):
            super().__init__()
            self.config_key = config_key
            self.old_value = old_value
            self.new_value = new_value

    def __init__(self, state: AgentState, **kwargs):
        super().__init__(id="strategy-container", **kwargs)
        self.state = state
        # Row index -> ParamSpec, rebuilt every time we repopulate the table.
        # Lets us resolve a clicked row back to its spec without relying on
        # label text (which may be formatted/localized).
        self._row_specs: list[Optional[ParamSpec]] = []
        # Snapshot: a coin that is switched off must keep its switch.
        self._asset_universe = list(config.MONITORED_ASSETS)

    def compose(self):
        yield Static("STRATEGY CONFIGURATION", id="strategy-header")

        with Horizontal(id="strategy-controls"):
            with Vertical(id="strategy-select-box"):
                yield Label("Strategy:")
                yield Select(
                    [
                        ("Trend Follower (CTA)", "trend_follower"),
                        ("Momentum (Weighted)", "momentum"),
                        ("Funding Carry", "funding_carry"),
                        ("Volatility Breakout", "volatility_breakout"),
                        ("Pairs Reversion", "pairs_reversion"),
                        ("AI Trader (Paper Only)", "ai_trader"),
                    ],
                    value=self.state.active_strategy,
                    allow_blank=False,
                    id="strategy-select",
                )

            with Vertical(id="strategy-button"):
                yield Label("")
                yield Button(
                    "Start Strategy",
                    id="strategy-start-btn",
                    variant="success",
                )

        yield Static("", id="strategy-disabled-notice")

        # Enabled-assets row: one Switch per coin in the app's universe.
        # Toggling rebuilds config.MONITORED_ASSETS in place — strategies
        # read this attribute at signal-generation time so the change
        # takes effect on the next strategy loop iteration (<=15s).
        #
        # Missing a coin here = can't enable it from the TUI, only via
        # editing config.py and restarting — matches the locked-in
        # "global allowlist only" decision.
        yield Label("Enabled Assets:", id="enabled-assets-label")
        with Horizontal(id="enabled-assets-row"):
            for coin in self._asset_universe:
                with Vertical(classes="asset-toggle-cell"):
                    yield Label(coin, classes="asset-toggle-label")
                    yield Switch(
                        value=coin in config.MONITORED_ASSETS,
                        id=f"asset-switch-{coin}",
                        classes="asset-switch",
                    )

        yield Static(
            STRATEGY_DESCRIPTIONS.get(self.state.active_strategy, ""),
            id="strategy-description",
        )

        yield Static(
            "Tip: click any parameter row (or press Enter) to edit its value.",
            id="strategy-params-hint",
        )

        yield DataTable(id="strategy-params-table", cursor_type="row")

        # Tuning-suggestions panel — hidden by default, appears below the
        # params table after the active strategy has been silent for
        # SUGGESTIONS_STALE_TICKS consecutive ticks. Reads live gate
        # counts from state.last_tick and resolves them to param nudges
        # via tuning_advice.suggest(). Zero action on its own — it tells
        # the user WHICH row to click in the table above.
        yield Static(
            "",
            id="suggestions-panel",
        )

    def on_mount(self):
        table = self.query_one("#strategy-params-table", DataTable)
        table.add_columns("Parameter", "Value")
        table.zebra_stripes = True
        self._populate_params_table(self.state.active_strategy)
        self._sync_header()
        self._sync_start_button()
        # Start hidden — we only know whether to show it once we have
        # tick data, and we never have any at mount time.
        self.query_one("#suggestions-panel", Static).display = False

    def _sync_header(self) -> None:
        banner = paper_banner(self.state)
        title = f"STRATEGY CONFIGURATION  •  {banner}" if banner else "STRATEGY CONFIGURATION"
        self.query_one("#strategy-header", Static).update(title)

    # ------------------------------------------------------------------
    # Table population
    # ------------------------------------------------------------------

    def _populate_params_table(self, strategy: str) -> None:
        """Fill the DataTable from schema, reading live config values.

        Called on initial mount, strategy change, and after any edit.
        """
        table = self.query_one("#strategy-params-table", DataTable)
        table.clear()
        self._row_specs = []

        specs = get_specs_for(strategy)
        if strategy == "ai_trader":
            from hyperagent.core import ai_limits as _al
            table.add_row("[b]─── AI Trader Guardrails (Read-Only) ───[/b]", "")
            self._row_specs.append(None)
            for label, val in (
                ("Mode", "paper only"),
                ("Model / Effort", f"{_al.CLAUDE_MODEL} / {_al.CLAUDE_EFFORT}"),
                ("Peak Drawdown", f"{_al.REDUCE_ONLY_DRAWDOWN_PCT:.0%} pause / {_al.STOP_DRAWDOWN_PCT:.0%} close all"),
                ("UTC Day Loss", f"{_al.MAX_DAY_LOSS_PCT:.0%} of 00:00 UTC equity"),
                ("Risk Per Trade", f"<= {_al.MAX_RISK_PER_TRADE_PCT:.0%} incl. fees & 0.2% slip"),
                ("Leverage", f"<= {_al.MAX_TOTAL_LEVERAGE:g}x total, {_al.MAX_COIN_LEVERAGE:g}x per coin"),
                ("Open Positions / Trades", f"<= {_al.MAX_OPEN_POSITIONS} open, {_al.MAX_NEW_TRADES_PER_DAY}/day"),
                ("Stop / Target / Hold", f"{_al.MIN_STOP_PCT:g}-{_al.MAX_STOP_PCT:g}% exact / <={_al.MAX_TARGET_PCT:g}% / <={_al.MAX_HOLD_HOURS / 24:g}d"),
                ("API Budget", f"${_al.DAILY_BUDGET_USD:g}/day, ${_al.MONTHLY_BUDGET_USD:g}/month"),
            ):
                table.add_row(label, val)
                self._row_specs.append(None)
            return

        # Group header: inserted as a spec-less row so users see the divide
        # between "this strategy's knobs" and "shared risk knobs".
        strategy_only = [s for s in specs if s.config_key in {
            sp.config_key for sp in _strategy_only_specs(strategy)
        }]
        risk_only = [s for s in specs if s not in strategy_only]

        if strategy_only:
            table.add_row("[b]─── Strategy ───[/b]", "")
            self._row_specs.append(None)
            for spec in strategy_only:
                self._add_spec_row(table, spec)

        if risk_only:
            table.add_row("[b]─── Risk & Sizing ───[/b]", "")
            self._row_specs.append(None)
            for spec in risk_only:
                self._add_spec_row(table, spec)

    def _add_spec_row(self, table: DataTable, spec: ParamSpec) -> None:
        raw = getattr(config, spec.config_key, None)
        value_str = spec.format(raw) if raw is not None else "?"
        table.add_row(spec.label, value_str)
        self._row_specs.append(spec)

    def _refresh_row(self, spec: ParamSpec) -> None:
        """Update one row in place after an edit (avoids full rebuild)."""
        table = self.query_one("#strategy-params-table", DataTable)
        try:
            row_index = self._row_specs.index(spec)
        except ValueError:
            # Spec no longer present (e.g. user switched strategy mid-edit)
            return
        raw = getattr(config, spec.config_key, None)
        table.update_cell_at(
            (row_index, 1),
            spec.format(raw) if raw is not None else "?",
        )

    # ------------------------------------------------------------------
    # UI events
    # ------------------------------------------------------------------

    def on_select_changed(self, event: Select.Changed):
        strategy = event.value
        # Select also reports its initial value on mount: not a switch.
        if event.select.id == "strategy-select" and strategy != self.state.active_strategy:
            self.state.active_strategy = strategy
            if self.state.is_running and strategy not in config.ENABLED_STRATEGIES:
                self.state.is_running = False
                self.state.status_message = "Stopped"
                self.state.add_log(
                    f"[STRATEGY] Stopped new entries: {strategy} is disabled"
                )

            desc_widget = self.query_one("#strategy-description", Static)
            desc_widget.update(STRATEGY_DESCRIPTIONS.get(strategy, ""))

            self._populate_params_table(strategy)
            self._sync_start_button()
            self._update_suggestions()
            # App.on_strategy_config_screen_strategy_changed resets
            # coaching state (state.silent_tick_count / active_suggestions)
            # so _update_suggestions() will naturally hide the panel on
            # the next refresh. No local counter to clear.
            self.post_message(self.StrategyChanged(strategy))

    def on_switch_changed(self, event: Switch.Changed):
        # Asset enable/disable switches. IDs follow pattern "asset-switch-<COIN>".
        sw_id = event.switch.id or ""
        if sw_id.startswith("asset-switch-"):
            coin = sw_id[len("asset-switch-") :]
            self._toggle_asset(coin, event.value)

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "strategy-start-btn":
            if self.state.is_running:
                self.state.is_running = False
                self.state.status_message = "Stopped"
                self.state.add_log("[STRATEGY] Stopped by user")
                # Coaching state cleared by
                # App.on_strategy_config_screen_strategy_toggled; the
                # panel auto-hides on the next UI refresh.
            elif self._strategy_enabled():
                self.state.is_running = True
                self.state.status_message = "Running"
                self.state.add_log(
                    f"[STRATEGY] Started: {self.state.active_strategy}"
                )
            else:
                self._sync_start_button()
                return

            self._sync_start_button()
            self.post_message(self.StrategyToggled(self.state.is_running))

    def _strategy_enabled(self) -> bool:
        active = self.state.active_strategy
        if active == "ai_trader" and getattr(self.state, "mode", "testnet") != "paper":
            return False
        if "ai_trader" in config.ENABLED_STRATEGIES and active != "ai_trader":
            return False
        return active in config.ENABLED_STRATEGIES

    def _sync_start_button(self) -> None:
        enabled = self._strategy_enabled()
        stopped_dd = getattr(self.state, "drawdown_stopped", False)
        running = self.state.is_running and enabled and not stopped_dd
        btn = self.query_one("#strategy-start-btn", Button)
        btn.disabled = (not enabled) or stopped_dd
        btn.label = "Stop Strategy" if running else "Start Strategy"
        btn.variant = "error" if running else "success"

        notice = self.query_one("#strategy-disabled-notice", Static)
        if stopped_dd:
            notice.update(
                "Stopped at 30% drawdown from peak equity — run `hyperagent resume` "
                "to confirm and re-enable entries."
            )
            notice.display = True
        elif self.state.active_strategy == "ai_trader" and getattr(self.state, "mode", "testnet") != "paper":
            notice.update(
                "AI Trader is paper mode only — launch with HYPERAGENT_MODE=paper "
                "HYPERAGENT_ENABLED_STRATEGIES=ai_trader."
            )
            notice.display = True
        elif "ai_trader" in config.ENABLED_STRATEGIES and self.state.active_strategy != "ai_trader":
            notice.update(
                "AI Trader is active and must be the only strategy that can open trades."
            )
            notice.display = True
        elif enabled:
            notice.display = False
        else:
            notice.update(
                "Disabled because no strategy made money after costs; "
                f"set HYPERAGENT_ENABLED_STRATEGIES={self.state.active_strategy} "
                "to enable for testing."
            )
            notice.display = True

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """A parameter row was activated (click or Enter). Open the edit modal."""
        table = self.query_one("#strategy-params-table", DataTable)
        if event.data_table is not table:
            return

        # Resolve row index -> spec. Section headers have None and are ignored.
        idx = table.get_row_index(event.row_key)
        if idx is None or idx >= len(self._row_specs):
            return
        spec = self._row_specs[idx]
        if spec is None:
            return  # section header row

        current_value = getattr(config, spec.config_key, None)
        if current_value is None:
            return

        # Build a cross-field invariant checker that the modal can call on
        # every keystroke. Closes over the CURRENT state.active_strategy and
        # the CURRENT config module, so invariants are always evaluated
        # against fresh values.
        strategy_name = self.state.active_strategy

        def _check_cross_field(new_value: Any) -> Optional[str]:
            # If the edit is an integer-kind, coerce before running invariants
            # — else comparisons like EMA_FAST<EMA_SLOW get confused by
            # float-vs-int mixing (30.0 == 30 numerically but trips some
            # strict-int checks elsewhere).
            if spec.kind in ("int", "seconds"):
                new_value = int(new_value)
            return check_invariants(config, strategy_name, spec.config_key, new_value)

        # Push the modal; callback runs on dismiss with the parsed new value
        # (or None if the user cancelled).
        def _on_save(new_value: Optional[Any]) -> None:
            if new_value is None:
                return
            self._apply_edit(spec, current_value, new_value)

        self.app.push_screen(
            EditParamModal(spec, current_value, extra_validator=_check_cross_field),
            _on_save,
        )

    # ------------------------------------------------------------------
    # Config mutation
    # ------------------------------------------------------------------

    def _apply_edit(self, spec: ParamSpec, old_value: Any, new_value: Any) -> None:
        """Mutate config module and refresh the row.

        Strategies read `config.X` on every generate_signal() call, so the
        new value takes effect on the next strategy loop iteration (within
        STRATEGY_POLL_INTERVAL, typically 15s).
        """
        # Preserve type: if the spec's canonical type is int but the parser
        # returned float (e.g. "30" parsed as 30.0), coerce back. This keeps
        # downstream type checks happy (e.g. `range(X)` needs int).
        if spec.kind in ("int", "seconds"):
            new_value = int(new_value)

        setattr(config, spec.config_key, new_value)
        self._refresh_row(spec)
        self.state.add_log(
            f"[CONFIG] {spec.config_key}: "
            f"{spec.format(old_value)} -> {spec.format(new_value)}"
        )
        self.post_message(self.ParamChanged(spec.config_key, old_value, new_value))

    def refresh_state(self, state: AgentState):
        self.state = state
        # is_running can change without a button press.
        self._sync_header()
        self._sync_start_button()
        self._update_suggestions()

    # ------------------------------------------------------------------
    # Tuning suggestions
    # ------------------------------------------------------------------

    def _update_suggestions(self) -> None:
        """Re-render the SuggestionsPanel from state-backed coaching data.

        All computation happens in app._update_coaching_surface (runs on
        the strategy worker thread, once per tick). This method just
        reads state.active_suggestions / active_alternatives and renders.
        Keeps the screen passive — no duplicate tick-counting logic.
        """
        panel = self.query_one("#suggestions-panel", Static)

        # No coaching when the agent isn't running, the strategy is disabled,
        # or when the worker decided nothing is actionable (both lists empty).
        if (
            not self.state.is_running
            or not self._strategy_enabled()
            or (
                not self.state.active_suggestions
                and not self.state.active_alternatives
            )
        ):
            panel.display = False
            return

        text = Text()
        minutes_silent = int(
            self.state.silent_tick_count * config.STRATEGY_POLL_INTERVAL / 60
        )
        text.append("Tuning suggestions — ", style="bold #d29922")
        text.append(
            f"no signal for {minutes_silent}m. Each would allow more, "
            "lower-quality signals; not validated. No trade is a valid outcome.\n",
            style="dim",
        )

        for s in self.state.active_suggestions:
            if s.config_key is None:
                text.append("  • ", style="dim")
                text.append(f"{s.rationale}\n", style="#8b949e italic")
                continue
            text.append("  • ", style="#d29922")
            text.append(f"{s.label}", style="bold white")
            text.append(f"  {s.current_display}", style="dim")
            text.append(" → ", style="dim")
            text.append(f"{s.suggested_display}", style="bold white")
            text.append(f"   ({s.rationale})\n", style="dim italic")

        for hint in self.state.active_alternatives:
            text.append("  ↳ ", style="#a371f7")
            text.append(f"{hint}\n", style="#a371f7")

        panel.update(text)
        panel.display = True

    # ------------------------------------------------------------------
    # Asset allowlist
    # ------------------------------------------------------------------

    def _toggle_asset(self, coin: str, enabled: bool) -> None:
        """Mutate config.MONITORED_ASSETS in response to a switch flip.

        Rebuilds the list from the universe snapshot so ordering stays
        stable. Logs the change to the Dashboard log so the user sees
        the effect. Strategies read config.MONITORED_ASSETS at signal-
        generation time so the toggle takes effect on the next loop.
        """
        universe = self._asset_universe
        current = set(config.MONITORED_ASSETS)
        if enabled:
            current.add(coin)
        else:
            current.discard(coin)

        # Preserve the original ordering from the universe snapshot.
        new_list = [c for c in universe if c in current]

        old_str = ",".join(config.MONITORED_ASSETS) or "(none)"
        new_str = ",".join(new_list) or "(none)"
        config.MONITORED_ASSETS = new_list

        self.state.add_log(
            f"[CONFIG] MONITORED_ASSETS: {old_str} -> {new_str}"
        )
        # Note: existing open positions are NOT closed when you disable a
        # coin — only new entries are blocked. This matches the locked-in
        # behavior: "Disabling a coin does NOT close its open position".


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strategy_only_specs(strategy: str):
    """Return the strategy-specific specs (without the shared risk specs).

    Mirrors the logic in param_schema.get_specs_for but isolates the
    strategy portion so we can render a visual divider between the two
    sections in the table.
    """
    from hyperagent.tui.param_schema import STRATEGY_SPECS
    return STRATEGY_SPECS.get(strategy, [])
