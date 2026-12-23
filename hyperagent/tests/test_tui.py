"""TUI behaviour tests: headless Textual, minimal host app, no workers."""

import asyncio
import logging
import re
import time
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Button, DataTable, Input, Select, Static, Switch

import hyperagent
from hyperagent import config
from hyperagent.core.state import (
    ActivePosition, AgentState, PendingEntry, Signal, TickDiagnostics, TradeRecord,
)
from hyperagent.tui import render, tuning_advice
from hyperagent.tui.param_schema import (
    STRATEGY_SPECS, ParamSpec, check_invariants, get_specs_for,
)
from hyperagent.tui.render import fmt_price
from hyperagent.tui.screens.analytics import AnalyticsScreen
from hyperagent.tui.screens.confirm_kill_modal import ConfirmKillModal
from hyperagent.tui.screens.dashboard import DashboardScreen
from hyperagent.tui.screens.edit_param_modal import EditParamModal
from hyperagent.tui.screens.reconcile_modal import ReconcileModal
from hyperagent.tui.screens.strategy_config import (
    STRATEGY_DESCRIPTIONS, StrategyConfigScreen,
)
from hyperagent.tui.screens.trade_journal import TradeJournalScreen
from hyperagent.tui.widgets.market_ticker import MarketTicker
from hyperagent.tui.widgets.positions_panel import PositionsPanel

PKG = Path(hyperagent.__file__).parent
CSS = PKG / "tui" / "styles.tcss"
ALL_SPECS = {s.config_key: s for n in STRATEGY_SPECS for s in get_specs_for(n)}


class Host(App):
    CSS_PATH = str(CSS)

    def __init__(self, widget=None):
        super().__init__()
        self.widget = widget
        self.changed = []

    def compose(self):
        if self.widget is not None:
            yield self.widget

    def on_strategy_config_screen_strategy_changed(self, event):
        self.changed.append(event.strategy)


def ui(widget, scenario, size=(120, 40)):
    """Run `await scenario(app, pilot)` with `widget` mounted."""

    async def go():
        app = Host(widget)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await scenario(app, pilot)

    asyncio.run(go())


def sig(coin="BTC", direction="LONG", **kw):
    kw.setdefault("strategy", "momentum")
    return Signal(coin, direction, score=60, confidence="MEDIUM", reason="why", **kw)


def pos(coin="BTC", side="long", entry=100.0, price=101.0, size=1.0, pnl=1.0, **kw):
    fields = dict(
        stop_loss_price=entry * 0.98, take_profit_price=entry * 1.05,
        trailing_stop_price=entry * 0.99, high_water_mark=price,
        signal=sig(coin, side.upper().replace("LONG", "LONG")),
        entry_time=1_700_000_000, unrealized_pnl=pnl,
    )
    fields.update(kw)
    return ActivePosition(coin, side, entry, price, size, **fields)


def trade(coin="BTC", pnl=1.0, strategy="momentum", side="long", **kw):
    return TradeRecord(
        coin, side, strategy, 100.0, 100.0 + pnl, 1.0, pnl, sig(coin),
        1_700_000_000, 1_700_000_100, **kw,
    )


def text(widget) -> str:
    return str(widget.render())


def rows(table) -> list:
    return [table.get_row_at(i) for i in range(table.row_count)]


# --- log panel ---------------------------------------------------------------


def test_log_keeps_flowing_after_the_buffer_wraps():
    state = AgentState()

    async def go(app, pilot):
        dash = app.query_one(DashboardScreen)
        log = dash.query_one("#log-panel")
        for i in range(100):
            state.add_log(f"line {i}.")
        dash.refresh_data(state)
        for i in range(100, 105):
            state.add_log(f"line {i}.")
        dash.refresh_data(state)
        dash.refresh_data(state)
        shown = "\n".join(s.text for s in log.lines)
        assert [shown.count(f"line {i}.") for i in range(105)] == [1] * 105

        # A burst larger than the buffer shows what is left of it, once.
        for i in range(1000, 1250):
            state.add_log(f"line {i}.")
        dash.refresh_data(state)
        shown = "\n".join(s.text for s in log.lines)
        assert shown.count("line 1249.") == 1 and "line 1149." not in shown

    ui(DashboardScreen(AgentState()), go)


def test_log_wraps_to_the_panel_and_survives_a_hidden_tab():
    state = AgentState()
    long = "[RISK] " + " ".join(f"word{i}" for i in range(40))

    async def go(app, pilot):
        dash = app.query_one(DashboardScreen)
        log = dash.query_one("#log-panel")
        dash.refresh_data(state)
        dash.display = False
        await pilot.pause()
        state.add_log(long)
        dash.refresh_data(state)
        dash.display = True
        await pilot.pause()
        assert "word39" in "".join(s.text for s in log.lines)
        assert log.virtual_size.width <= log.scrollable_content_region.width

    ui(DashboardScreen(state), go)


# --- market ticker -----------------------------------------------------------


def test_ticker_shows_change_since_session_start():
    async def go(app, pilot):
        ticker = app.query_one(MarketTicker)
        ticker.update_prices({"BTC": 100.0})
        ticker.update_prices({"BTC": 103.0})
        ticker.update_prices({"BTC": 103.0})  # the next 1-second refresh
        assert "+3.00%" in text(ticker)
        assert "since app start" in text(ticker)

    ui(MarketTicker(), go)


# --- tick panel --------------------------------------------------------------


def test_closest_miss_is_described_not_scored(enabled_strategies):
    tick = TickDiagnostics(strategy="pairs_reversion", gate_rejections={"zscore_beyond_stop": 1})
    tick.note_candidate("BTC/ETH", 112, "z=+4.48 corr=0.80")
    state = AgentState(is_running=True, last_tick=tick, last_tick_time=time.time())

    async def go(app, pilot):
        app.query_one(DashboardScreen).refresh_data(state)
        shown = text(app.query_one("#strategy-tick-panel"))
        assert "closest: BTC/ETH z=+4.48 corr=0.80" in shown and "112" not in shown

    ui(DashboardScreen(state), go)


# --- param schema ------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(ALL_SPECS))
def test_default_is_editable_and_round_trips(key):
    spec, default = ALL_SPECS[key], getattr(config, key)
    assert spec.validate(default) is None
    assert spec.parse(spec.format(default)) == pytest.approx(default, rel=1e-9)
    for bound in (spec.min, spec.max):
        assert spec.validate(spec.parse(spec.format(bound))) is None


@pytest.mark.parametrize("strategy", sorted(STRATEGY_SPECS))
def test_defaults_pass_invariants(strategy):
    for spec in get_specs_for(strategy):
        key = spec.config_key
        assert check_invariants(config, strategy, key, getattr(config, key)) is None


def test_schema_matches_the_selectable_strategies():
    assert set(STRATEGY_SPECS) == set(STRATEGY_DESCRIPTIONS)


def test_bare_percent_input_is_a_percent():
    pct = ALL_SPECS["MAX_DAILY_LOSS_PCT"]
    assert pct.parse("0.5") == pytest.approx(0.005)
    assert pct.parse("0.5%") == pytest.approx(0.005)
    assert pct.parse("5") == pytest.approx(0.05)
    assert ALL_SPECS["FUNDING_THRESHOLD"].parse("0.03") == pytest.approx(0.0003)


def test_values_survive_the_display_format():
    assert ParamSpec("X", "x", "pct").format(0.0123456) == "1.23456%"
    assert ParamSpec("X", "x", "usd").format(12.5) == "$12.50"
    assert ParamSpec("X", "x", "usd").format(1500) == "$1,500"


def test_decimal_comma_is_rejected_not_multiplied():
    usd = ParamSpec("X", "x", "usd")
    assert usd.parse("$1,500") == 1500
    assert usd.parse("1,234,567.5") == 1234567.5
    for bad in ("0,5", "12,5", "1,5000", "0,500"):
        with pytest.raises(ValueError):
            usd.parse(bad)


@pytest.mark.parametrize("strategy,key,value", [
    ("volatility_breakout", "BREAKOUT_LOOKBACK_CANDLES", 25),
    ("momentum", "MOMENTUM_VOTE_THRESHOLD", 30),
    ("pairs_reversion", "PAIRS_LOOKBACK_HOURS", 12),
    ("pairs_reversion", "PAIRS_LOOKBACK_HOURS", 13),
])
def test_edits_that_would_silence_or_do_nothing_are_refused(strategy, key, value):
    config.BREAKOUT_SQUEEZE_BARS = 10
    assert ALL_SPECS[key].validate(value) is None
    assert check_invariants(config, strategy, key, value)


def test_z_stop_must_be_reachable_within_the_lookback():
    def refused(key, value):
        return check_invariants(config, "pairs_reversion", key, value)

    # A lone outlier among n values has the largest possible |z|: sqrt(n-1).
    assert not refused("PAIRS_LOOKBACK_HOURS", 14)
    config.PAIRS_LOOKBACK_HOURS = 24
    assert not refused("PAIRS_ZSCORE_STOP", 4.7)
    assert "4.80" in refused("PAIRS_ZSCORE_STOP", 4.8)


def test_help_explains_the_backup_stop():
    # At defaults the trail sits inside the hard stop, so it exits first.
    assert config.TREND_TRAIL_ATR_MULT < config.TREND_STOP_ATR_MULT
    assert "backup stop" in ALL_SPECS["TREND_STOP_ATR_MULT"].help
    assert "backup stop" in ALL_SPECS["NATIVE_STOP_WIDEN_MULT"].help


# --- strategy screen ---------------------------------------------------------


def test_mounting_is_not_a_strategy_switch_and_blank_is_impossible():
    state = AgentState()

    async def go(app, pilot):
        assert app.changed == []
        select = app.query_one("#strategy-select", Select)
        with pytest.raises(Exception):
            select.value = Select.NULL
        select.value = "pairs_reversion"
        await pilot.pause()
        assert state.active_strategy == "pairs_reversion"
        assert app.changed == ["pairs_reversion"]
        labels = [r[0] for r in rows(app.query_one("#strategy-params-table", DataTable))]
        assert "Z-Score Entry" in labels and "RSI Period" not in labels

    ui(StrategyConfigScreen(state), go)


def test_switching_while_running_keeps_running(enabled_strategies):
    state = AgentState(is_running=True)

    async def go(app, pilot):
        app.query_one("#strategy-select", Select).value = "funding_carry"
        await pilot.pause()
        app.query_one(StrategyConfigScreen).refresh_state(state)
        assert state.is_running
        assert str(app.query_one("#strategy-start-btn", Button).label) == "Stop Strategy"

    ui(StrategyConfigScreen(state), go)


def test_start_button_follows_state_changed_elsewhere(enabled_strategies):
    state = AgentState()

    async def go(app, pilot):
        screen = app.query_one(StrategyConfigScreen)
        btn = app.query_one("#strategy-start-btn", Button)
        await pilot.click("#strategy-start-btn")
        assert state.is_running and str(btn.label) == "Stop Strategy"
        assert btn.styles.background.hex == "#DA3633"
        state.is_running = False
        screen.refresh_state(state)
        assert str(btn.label) == "Start Strategy" and btn.variant == "success"

    ui(StrategyConfigScreen(state), go)


def test_disabled_asset_keeps_its_switch():
    async def go(app, pilot):
        app.query_one("#asset-switch-ETH", Switch).value = False
        await pilot.pause()
        assert "ETH" not in config.MONITORED_ASSETS
        assert "ETH" in app.query_one(StrategyConfigScreen)._asset_universe
        app.query_one("#asset-switch-ETH", Switch).value = True
        await pilot.pause()
        assert config.MONITORED_ASSETS[:2] == ["BTC", "ETH"]

    ui(StrategyConfigScreen(AgentState()), go)


def test_asset_switches_come_from_config_of_this_run():
    config.MONITORED_ASSETS = ["BTC", "HYPE"]

    async def go(app, pilot):
        assert [s.id for s in app.query(Switch)] == ["asset-switch-BTC", "asset-switch-HYPE"]

    ui(StrategyConfigScreen(AgentState()), go)


def test_header_row_is_inert_and_edit_applies_to_config():
    state = AgentState(active_strategy="funding_carry")

    async def go(app, pilot):
        table = app.query_one("#strategy-params-table", DataTable)
        table.focus()
        await pilot.press("enter")  # row 0 is a section header
        await pilot.pause()
        assert not isinstance(app.screen, EditParamModal)
        await pilot.press("down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, EditParamModal)
        field = app.screen.query_one(Input)
        field.value = "50"  # 50%/h: out of range
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, EditParamModal)
        field.value = "0.01"
        await pilot.press("enter")
        await pilot.pause()
        assert config.FUNDING_THRESHOLD == pytest.approx(0.0001)
        assert table.get_row_at(1)[1] == "0.01%"

    ui(StrategyConfigScreen(state), go)


def test_descriptions_and_help_do_not_quote_tunables_or_sharpe():
    helps = " ".join(s.help for s in ALL_SPECS.values())
    for blob in (*STRATEGY_DESCRIPTIONS.values(), helps):
        assert "sharpe" not in blob.lower()
        assert "33%" not in blob and "σ" not in blob
    for blob in STRATEGY_DESCRIPTIONS.values():
        assert not re.search(r"\d+(\.\d+)?%|>= ?\d|\$\d|\(\d", blob)


# --- tuning advice -----------------------------------------------------------


def _gated(strategy, gate):
    return tuning_advice.suggest(
        strategy, TickDiagnostics(strategy=strategy, gate_rejections={gate: 3})
    )


@pytest.mark.parametrize("strategy", sorted(tuning_advice._ADVICE))
def test_repeated_suggestions_stay_acceptable_to_the_editor(strategy):
    for gate, advice in tuning_advice._ADVICE[strategy].items():
        if advice.config_key is None:
            continue
        spec = ALL_SPECS[advice.config_key]
        for _ in range(12):  # keep applying the advice until it dries up
            found = _gated(strategy, gate)
            if not found:
                break
            value = found[0].suggested_value
            assert spec.validate(value) is None
            assert check_invariants(config, strategy, spec.config_key, value) is None
            setattr(config, spec.config_key, value)
        else:
            pytest.fail(f"{gate} never reaches its bound")


def test_advice_only_names_gates_the_strategies_emit():
    source = "".join(p.read_text() for p in (PKG / "strategies").glob("*.py"))
    emitted = set(re.findall(r'reject\(\s*"(\w+)"', source))
    named = {g for table in tuning_advice._ADVICE.values() for g in table}
    assert named <= emitted
    assert set(tuning_advice._ADVICE) == set(STRATEGY_SPECS)


def test_advice_wording_is_neutral(enabled_strategies):
    for table in tuning_advice._ADVICE.values():
        for advice in table.values():
            assert "55" not in advice.rationale
            if advice.config_key:
                assert advice.rationale.startswith("Would ")

    state = AgentState(is_running=True, silent_tick_count=40)
    state.active_suggestions = _gated("momentum", "adx_below_gate")

    async def go(app, pilot):
        app.query_one(StrategyConfigScreen).refresh_state(state)
        panel = app.query_one("#suggestions-panel", Static)
        assert panel.display and "not validated" in text(panel)

    ui(StrategyConfigScreen(state), go)


def test_funding_hint_does_not_claim_a_signal():
    state = AgentState(funding_rates={"BTC": 0.0005, "GONE": -0.9}, funding_updated=time.time())
    (hint,) = tuning_advice.probe_alternatives("momentum", state)
    assert "BTC" in hint and "trend filter" in hint
    assert "would signal" not in hint
    assert tuning_advice.probe_alternatives("funding_carry", state) == []
    state.funding_updated -= config.FUNDING_MAX_AGE_SEC + 5
    assert tuning_advice.probe_alternatives("momentum", state) == []
    state.funding_updated = time.time()
    config.MONITORED_ASSETS = []
    assert tuning_advice.probe_alternatives("momentum", state) == []


# --- journal -----------------------------------------------------------------


def test_journal_updates_open_rows_and_equal_count_swaps():
    p = pos(price=101.0, pnl=1.0)
    state = AgentState(positions=[p])

    async def go(app, pilot):
        screen = app.query_one(TradeJournalScreen)
        table = app.query_one("#journal-table", DataTable)
        screen.refresh_journal(state)
        p.current_price, p.unrealized_pnl = 90.0, -10.0
        screen.refresh_journal(state)
        assert table.get_row_at(0)[6:8] == ["$90.0000", "-$10.00"]
        # One position replaced by another between two refreshes.
        state.positions = [pos("ETH")]
        screen.refresh_journal(state)
        assert table.get_row_at(0)[3] == "ETH"

    ui(TradeJournalScreen(state), go)


def test_journal_keeps_the_cursor_when_a_trade_closes():
    state = AgentState(trade_history=[trade(pnl=i) for i in range(50)])

    async def go(app, pilot):
        screen = app.query_one(TradeJournalScreen)
        table = app.query_one("#journal-table", DataTable)
        screen.refresh_journal(state)
        await pilot.pause()
        table.move_cursor(row=30)
        await pilot.pause()
        table.scroll_to(y=table.scroll_y + 5, animate=False)  # cursor mid-view
        await pilot.pause()
        scroll = table.scroll_y
        assert scroll > 5
        state.trade_history.append(trade(exit_reason="take_profit"))
        screen.refresh_journal(state)
        await pilot.pause()
        assert (table.cursor_row, table.scroll_y) == (30, scroll)
        assert "take_profit" in table.get_row_at(0)[8]

    ui(TradeJournalScreen(state), go)


def test_realized_covers_the_same_trades_as_the_closed_count():
    # Yesterday's win was restored from disk; daily_pnl only has today's loss.
    state = AgentState(
        trade_history=[trade(pnl=30.0), trade(pnl=-5.0)],
        total_trades=2, winning_trades=1, daily_pnl=-5.0,
    )

    async def go(app, pilot):
        app.query_one(TradeJournalScreen).refresh_journal(state)
        summary = text(app.query_one("#journal-summary"))
        assert "Closed: 2" in summary
        assert "Realized: +$25.00" in summary
        assert "Today (UTC): -$5.00" in summary

    ui(TradeJournalScreen(state), go)


def test_nothing_on_the_dashboard_is_hidden_or_overlapping():
    state = AgentState(positions=[pos()], is_running=True)
    state.prices = {c: 1.0 for c in config.MONITORED_ASSETS}

    async def go(app, pilot):
        app.query_one(DashboardScreen).refresh_data(state)
        await pilot.pause()
        ids = ("status-bar", "strategy-tick-panel", "market-panel", "dashboard-row3")
        regions = [app.query_one(f"#{i}").region for i in ids]
        for upper, lower in zip(regions, regions[1:]):
            assert upper.height >= 3 and lower.y >= upper.bottom
        assert regions[-1].bottom <= app.size.height

    ui(DashboardScreen(state), go)


def test_journal_summary_and_param_table_have_room(enabled_strategies):
    state = AgentState(is_running=True, silent_tick_count=40)
    state.active_suggestions = _gated("momentum", "adx_below_gate")

    async def journal(app, pilot):
        assert app.query_one("#journal-summary").content_size.height >= 1

    async def params(app, pilot):
        app.query_one(StrategyConfigScreen).refresh_state(state)
        await pilot.pause()
        assert app.query_one("#strategy-params-table").content_size.height >= 5

    ui(TradeJournalScreen(state), journal)
    ui(StrategyConfigScreen(state), params)


# --- positions panel ---------------------------------------------------------


def test_small_prices_keep_their_digits():
    assert fmt_price(0.08123) == "$0.08123"
    assert fmt_price(0.00001234) == "$0.00001234"
    assert fmt_price(84_532.4) == "$84,532"


def test_positions_panel_shows_both_stops_and_untracked_coins():
    p = pos("DOGE", entry=0.08123, price=0.0824, stop_loss_price=0.0796,
            trailing_stop_price=0.0811)
    state = AgentState(positions=[p], untracked_coins={"SOL", "AVAX"}, untracked_notional=1234.5)

    async def go(app, pilot):
        panel = app.query_one(PositionsPanel)
        panel.update_positions(state)
        shown = text(panel)
        for part in ("$0.08123", "$0.08240", "$0.08110 (trailing)", "$0.07960 (hard)",
                     "AVAX, SOL ($1,234)", "blocked"):
            assert part in shown
        state.positions = []
        panel.update_positions(state)
        assert "AVAX, SOL" in text(panel) and "No open positions" in text(panel)

    ui(PositionsPanel(), go)


def test_dashboard_warns_about_an_unconfirmed_entry():
    entry = PendingEntry(sig("ETH", "SHORT"), "0x1", 0.25, False, time.time() - 14)
    state = AgentState(pending_entries=[entry], positions=[pos()])

    async def go(app, pilot):
        dash, panel = app.query_one(DashboardScreen), app.query_one(PositionsPanel)
        dash.refresh_data(state)
        shown = text(panel)
        assert "NOT confirmed: SHORT 0.25 ETH, sent 14s ago" in shown
        assert "All new entries wait" in shown and "BTC LONG" in shown
        state.pending_entries = []
        dash.refresh_data(state)
        assert "NOT confirmed" not in text(panel)

    ui(DashboardScreen(state), go)


# --- modals ------------------------------------------------------------------


def _modal(modal, scenario):
    result = []

    async def go(app, pilot):
        app.push_screen(modal, result.append)
        await pilot.pause()
        await scenario(app, pilot)
        await pilot.pause()

    ui(None, go)
    return result


def test_enter_never_confirms_a_kill():
    async def focused(app, pilot):
        assert "(n)" in str(app.screen.query_one("#kill-modal-cancel", Button).label)
        await pilot.press("enter")

    async def unfocused(app, pilot):
        app.screen.set_focus(None)
        await pilot.press("enter")

    async def yes(app, pilot):
        await pilot.press("y")

    assert _modal(ConfirmKillModal(position_count=2), focused) == [False]
    assert _modal(ConfirmKillModal(position_count=2), unfocused) == []
    assert _modal(ConfirmKillModal(position_count=2), yes) == [True]


def _reconcile():
    return ReconcileModal([
        dict(coin="DOGE", side="long", size=100, entry_price=0.05123, current_price=0.0555)
    ])


def test_reconcile_cycles_with_enter_and_space():
    async def go(app, pilot):
        table = app.screen.query_one(DataTable)
        assert table.get_row_at(0)[3:] == ["$0.05123", "$0.05550", "ADOPT"]
        await pilot.press("enter")
        assert table.get_row_at(0)[5] == "CLOSE"
        await pilot.press("space")
        assert table.get_row_at(0)[5] == "IGNORE"
        await pilot.press("c")

    assert _modal(_reconcile(), go) == [{"DOGE": "ignore"}]


def test_reconcile_confirm_adopts_and_cancel_ignores():
    async def confirm(app, pilot):
        await pilot.press("c")

    async def cancel(app, pilot):
        await pilot.press("escape")

    assert _modal(_reconcile(), confirm) == [{"DOGE": "adopt"}]
    assert _modal(_reconcile(), cancel) == [{"DOGE": "ignore"}]


# --- analytics ---------------------------------------------------------------


def test_analytics_tables_keep_the_cursor():
    state = AgentState(trade_history=[trade(c, pnl=n) for n, c in enumerate("ABCDEF")])

    async def go(app, pilot):
        screen = app.query_one(AnalyticsScreen)
        table = app.query_one("#analytics-coin-table", DataTable)
        screen.refresh_data(state)
        table.move_cursor(row=4)
        state.trade_history.append(trade("F", pnl=1.0))
        screen.refresh_data(state)
        assert table.cursor_row == 4
        assert table.get_row_at(0)[:2] == ["F", "2"]

    ui(AnalyticsScreen(state), go)


def test_bar_chart_gives_every_group_its_own_bar():
    state = AgentState(trade_history=[
        trade("WIN", 5.0), trade("MID", 3.0), trade("LOSS", -4.0), trade("BAD", -2.0),
    ])

    async def go(app, pilot):
        app.query_one(AnalyticsScreen).refresh_data(state)
        plt = app.query_one("#analytics-coin-plot").plt
        plt.plotsize(60, 16)
        chart = re.sub(r"\x1b\[[\d;]*m", "", plt.build())
        order = re.findall(r"(\w+)┤", chart)
        assert order == ["WIN", "MID", "BAD", "LOSS"]

    ui(AnalyticsScreen(state), go)


@pytest.mark.parametrize("samples", [
    [], [100.0], [100.0, 100.0], [0.0, 0.0], [0.0, 5.0], [100.0, 90.0, 95.0],
])
def test_equity_chart_handles_few_samples(samples):
    now = time.time()
    state = AgentState()
    state.equity_history.extend(
        (now - 30 * (len(samples) - i), eq) for i, eq in enumerate(samples)
    )

    async def go(app, pilot):
        app.query_one(AnalyticsScreen).refresh_data(state)
        await pilot.pause()
        assert not state.log_lines  # nothing reported as failed

    render._reported.clear()
    ui(AnalyticsScreen(state), go)


def test_a_broken_panel_is_reported_once_and_does_not_stop_the_rest(caplog):
    state = AgentState(trade_history=[trade()])

    async def go(app, pilot):
        screen = app.query_one(AnalyticsScreen)

        def boom():
            raise RuntimeError("boom")

        screen._refresh_equity_chart = boom
        for _ in range(3):
            screen.refresh_data(state)
        assert app.query_one("#analytics-coin-table", DataTable).row_count == 1

    render._reported.clear()
    with caplog.at_level(logging.ERROR, logger="hyperagent.tui.render"):
        ui(AnalyticsScreen(state), go)
    assert len(caplog.records) == 1
    assert sum("boom" in line for line in state.log_lines) == 1


# --- stylesheet --------------------------------------------------------------


def test_every_css_id_and_class_is_used():
    css = re.sub(r"/\*.*?\*/|\{[^}]*\}", "", CSS.read_text(), flags=re.S)
    source = "".join(p.read_text() for p in PKG.rglob("*.py"))
    names = set(re.findall(r"[#.]([a-z][\w-]*)", css))
    textual_own = {n for n in names if n.startswith("datatable--")}
    assert not {n for n in names - textual_own if n not in source}


# --- disabled strategy UI ----------------------------------------------------


def test_disabled_strategy_ui_start_state_and_params_viewable():
    assert config.ENABLED_STRATEGIES == frozenset()
    state = AgentState()

    async def go(app, pilot):
        btn = app.query_one("#strategy-start-btn", Button)
        notice = app.query_one("#strategy-disabled-notice", Static)
        select = app.query_one("#strategy-select", Select)
        assert btn.disabled is True
        assert str(btn.label) == "Start Strategy"
        assert notice.display is True
        assert "HYPERAGENT_ENABLED_STRATEGIES=momentum" in text(notice)

        await pilot.click("#strategy-start-btn")
        assert state.is_running is False

        # Switching to another disabled strategy keeps Start disabled but shows its params.
        select.value = "pairs_reversion"
        await pilot.pause()
        labels = [r[0] for r in rows(app.query_one("#strategy-params-table", DataTable))]
        assert "Z-Score Entry" in labels
        assert btn.disabled is True
        assert "HYPERAGENT_ENABLED_STRATEGIES=pairs_reversion" in text(notice)

    ui(StrategyConfigScreen(state), go)


def test_enabled_strategy_enables_start_and_switching_to_disabled_stops(monkeypatch):
    monkeypatch.setattr(config, "ENABLED_STRATEGIES", frozenset({"momentum"}))
    state = AgentState(active_strategy="momentum")

    async def go(app, pilot):
        btn = app.query_one("#strategy-start-btn", Button)
        notice = app.query_one("#strategy-disabled-notice", Static)
        select = app.query_one("#strategy-select", Select)

        assert btn.disabled is False
        assert notice.display is False

        await pilot.click("#strategy-start-btn")
        assert state.is_running is True
        assert str(btn.label) == "Stop Strategy"

        # Switching from running enabled strategy to a disabled one stops entries.
        select.value = "funding_carry"
        await pilot.pause()
        assert state.active_strategy == "funding_carry"
        assert state.is_running is False
        assert btn.disabled is True
        assert str(btn.label) == "Start Strategy"
        assert notice.display is True
        assert "HYPERAGENT_ENABLED_STRATEGIES=funding_carry" in text(notice)

    ui(StrategyConfigScreen(state), go)


def test_dashboard_and_strategy_hide_running_and_suggestions_when_disabled():
    assert config.ENABLED_STRATEGIES == frozenset()
    tick = TickDiagnostics(strategy="momentum", gate_rejections={"adx_below_gate": 5})
    state = AgentState(
        active_strategy="momentum",
        is_running=True,
        last_tick=tick,
        last_tick_time=time.time(),
        silent_tick_count=40,
        active_suggestions=_gated("momentum", "adx_below_gate"),
        active_alternatives=["BTC funding +0.0500%/h is above threshold"],
    )

    async def check_dashboard(app, pilot):
        app.query_one(DashboardScreen).refresh_data(state)
        status = text(app.query_one("#status-bar"))
        tick_text = text(app.query_one("#strategy-tick-panel"))
        assert "DISABLED" in status and "RUNNING" not in status
        assert "disabled" in tick_text
        assert "Looser gate" not in tick_text
        assert "BTC funding" not in tick_text
        assert "no signal" not in tick_text

    async def check_strategy(app, pilot):
        app.query_one(StrategyConfigScreen).refresh_state(state)
        assert app.query_one("#suggestions-panel", Static).display is False
        assert app.query_one("#strategy-start-btn", Button).disabled is True

    ui(DashboardScreen(state), check_dashboard)
    ui(StrategyConfigScreen(state), check_strategy)
