"""Tests for peak drawdown limits, decision records, report, CLI commands, and PAPER UI."""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

from hyperagent import app as app_module
from hyperagent import config
from hyperagent.core import risk as risk_module
from hyperagent.core.records import (
    DecisionRecorder,
    format_report,
    generate_report,
    list_record_files,
)
from hyperagent.core.state import AgentState
from hyperagent.core.store import load_state, paper_account_path, save_state, state_path
from hyperagent.tui.screens.analytics import AnalyticsScreen
from hyperagent.tui.screens.dashboard import DashboardScreen
from hyperagent.tui.screens.strategy_config import StrategyConfigScreen
from hyperagent.tui.screens.trade_journal import TradeJournalScreen

from test_app import (  # noqa: F401
    FakeClient,
    exits,
    hold,
    logs,
    make_app,
    monitor_cycle,
    position,
    rejections,
    signal,
)
from test_tui import text, ui


# ---------------------------------------------------------------------------
# Peak drawdown limits (15% reduce-only, 30% stop)
# ---------------------------------------------------------------------------


def test_drawdown_exact_boundaries_and_recovery(make_app, enabled_strategies):
    make_app.client.equity = (100.0, 100.0)
    app = make_app()
    assert app.state.peak_equity == pytest.approx(100.0)
    assert app.state.drawdown_mode == "normal"

    # Just inside 15% (85.01): entries allowed.
    app.client.equity = (85.01, 85.01)
    app._refresh_equity()
    assert app.state.drawdown_mode == "normal"
    assert app.risk.check_drawdown_limits() is None

    # Exact 15% boundary (85.00): reduce-only -> no new entries.
    app.client.equity = (85.0, 85.0)
    app._refresh_equity()
    assert app.state.drawdown_mode == "reduce_only"
    assert not app.state.drawdown_stopped
    assert app._handle_signal(signal("BTC")) == "drawdown_reduce_only"
    assert app.client.orders == []

    # Recovery below 15% drop (85.01): entries allowed again.
    app.client.equity = (85.01, 85.01)
    app._refresh_equity()
    assert app.state.drawdown_mode == "normal"
    assert app._handle_signal(signal("BTC")) is None
    assert len(app.state.positions) == 1

    # Just above 30% drop (70.01): reduce-only, positions stay open.
    app.client.equity = (70.01, 70.01)
    app._refresh_equity()
    assert app.state.drawdown_mode == "reduce_only"
    assert not app.state.drawdown_stopped
    assert len(app.state.positions) == 1
    assert app._handle_signal(signal("ETH")) == "drawdown_reduce_only"

    # Exact 30% boundary (70.00): stop -> closes all positions & refuses entries.
    app.client.equity = (70.0, 70.0)
    app._refresh_equity()
    assert app.state.drawdown_stopped is True
    assert app.state.drawdown_mode == "stopped"
    assert app.state.positions == []
    assert exits(app) == [("BTC", "drawdown_stop")]

    # Even if equity recovers to 100, stop stays latched until `hyperagent resume`.
    app.client.equity = (100.0, 100.0)
    app._refresh_equity()
    assert app.state.drawdown_stopped is True
    assert app._handle_signal(signal("ETH")) == "drawdown_stop"
    assert len(app.client.orders) == 1  # only the earlier BTC entry before 30% stop


def test_drawdown_unknown_and_stale_equity_never_triggers_stop_but_blocks_entries(
    make_app, enabled_strategies, monkeypatch
):
    make_app.client.equity = (100.0, 100.0)
    app = make_app()
    hold(app, position("BTC"))

    # Equity read fails -> account_value becomes 0 (unknown).
    app.client.down = True
    app._refresh_equity()
    assert app.state.account_value == 0.0
    assert app.state.peak_equity == pytest.approx(100.0)
    assert not app.state.drawdown_stopped
    assert app.state.drawdown_mode == "normal"
    assert len(app.state.positions) == 1, "unknown equity must never close positions"
    assert app._handle_signal(signal("ETH")) == "equity_unknown"

    # Equity comes back, then goes stale beyond MAX_EQUITY_AGE (while sync stays fresh).
    app.client.down = False
    app.client.equity = (95.0, 95.0)
    app._refresh_equity()
    # Not by rewinding equity_updated: monotonic() is near 0 on a machine that just started.
    monkeypatch.setattr(config, "MAX_EQUITY_AGE", -1)
    assert app.risk.is_equity_fresh() is False
    assert app._handle_signal(signal("ETH")) == "equity_unknown"
    # Even if account_value is manually set to 60 while stale, update_peak_drawdown ignores it.
    app.state.account_value = 60.0
    transition, should_stop = app.risk.update_peak_drawdown()
    assert (transition, should_stop) == (None, False)
    assert not app.state.drawdown_stopped
    assert len(app.state.positions) == 1


def test_drawdown_survives_restart_and_resume_clears_it(
    make_app, enabled_strategies, monkeypatch, capsys
):
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", "0x" + "11" * 32)
    make_app.client.equity = (200.0, 200.0)
    app = make_app()
    app.client.equity = (140.0, 140.0)  # exact 30% drop
    app._refresh_equity()
    assert app.state.drawdown_stopped is True

    # Restart: peak and stop must survive.
    again = make_app(ready=False)
    assert again.state.peak_equity == pytest.approx(200.0)
    assert again.state.drawdown_stopped is True
    again.state.is_running = True
    again.client.equity = (195.0, 195.0)
    again._account_cycle()
    assert again._handle_signal(signal("BTC")) == "drawdown_stop"
    assert again.client.orders == []

    # Declining `hyperagent resume` leaves stop active.
    monkeypatch.setattr("builtins.input", lambda _p="": "n")
    with pytest.raises(SystemExit):
        app_module._cmd_resume()
    check = AgentState()
    assert load_state(check) and check.drawdown_stopped is True

    # Confirming `hyperagent resume` clears stop and resets peak to current equity.
    monkeypatch.setattr(app_module, "HyperLiquidClient", lambda **kw: make_app.client)
    make_app.client.equity = (150.0, 150.0)
    monkeypatch.setattr("builtins.input", lambda _p="": "y")
    app_module._cmd_resume()
    out = capsys.readouterr().out
    assert "Resumed" in out and "150.00" in out

    restarted = make_app(ready=False)
    assert restarted.state.drawdown_stopped is False
    assert restarted.state.peak_equity == pytest.approx(150.0)
    restarted.state.is_running = True
    restarted._account_cycle()
    assert restarted._handle_signal(signal("BTC")) is None
    assert [p.coin for p in restarted.state.positions] == ["BTC"]


def test_drawdown_during_open_close_does_not_block_or_double_close(make_app):
    make_app.client.equity = (100.0, 100.0)
    app = make_app()
    btc = position("BTC")
    eth = position("ETH", entry=10.0)
    hold(app, btc, eth)

    in_flight = threading.Event()
    release = threading.Event()
    orig_close = app.client.close_position

    async def slow_btc_close(coin):
        if coin == "BTC":
            in_flight.set()
            assert release.wait(5)
        return await orig_close(coin)

    app.client.close_position = slow_btc_close

    closer = threading.Thread(
        target=lambda: asyncio.run(app.risk.close_positions([btc], "RISK", "stop_loss"))
    )
    closer.start()
    assert in_flight.wait(5)
    assert "BTC" in app.state.closing

    # Hit 15% then 30% while BTC close is still in flight.
    app.client.equity = (85.0, 85.0)
    app._refresh_equity()
    assert app.state.drawdown_mode == "reduce_only"

    app.client.equity = (70.0, 70.0)
    app._refresh_equity()
    assert app.state.drawdown_stopped is True
    # ETH was closed immediately without waiting for BTC.
    assert app.client.closed == ["ETH"]
    assert exits(app) == [("ETH", "drawdown_stop")]

    # Finish BTC's in-flight close: recorded exactly once!
    release.set()
    closer.join(5)
    assert not closer.is_alive()
    assert app.state.positions == []
    assert sorted(exits(app)) == [("BTC", "stop_loss"), ("ETH", "drawdown_stop")]


def test_stop_at_30pct_while_close_fails_keeps_retrying_and_survives_restart(make_app):
    make_app.client.equity = (100.0, 100.0)
    app = make_app()
    hold(app, position("BTC"))

    app.client.close_fails = True
    app.client.equity = (70.0, 70.0)
    app._refresh_equity()

    # Stop latched and saved, but unconfirmed close keeps position tracked.
    assert app.state.drawdown_stopped is True
    assert len(app.state.positions) == 1
    assert exits(app) == []

    # Restart while still stopped and open; once closes work again, monitor finishes closing.
    again = make_app(ready=False)
    assert again.state.drawdown_stopped is True
    assert len(again.state.positions) == 1
    again.client.close_fails = False
    monitor_cycle(again)
    assert again.state.positions == []
    assert exits(again) == [("BTC", "drawdown_stop")]


def test_daily_limit_still_applies_at_100_balance(make_app, enabled_strategies):
    make_app.client.equity = (100.0, 100.0)
    app = make_app()
    # Peak drawdown is only 5% (well below 15%), but 5% daily limit ($5 on $100) blocks entry.
    app.state.daily_pnl = -5.0
    assert app.risk.check_drawdown_limits() is None
    assert app._handle_signal(signal("BTC")) == "daily_loss_or_maxpos"


# ---------------------------------------------------------------------------
# Decision records, full disk, and `hyperagent report`
# ---------------------------------------------------------------------------


def test_decision_records_cover_lifecycle_link_entry_to_exit_and_never_write_keys(
    make_app, enabled_strategies, monkeypatch
):
    secret_key = "0x" + "9a" * 32
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", secret_key)
    make_app.client.equity = (100.0, 100.0)
    app = make_app()

    # Open a trade, then refuse a duplicate coin, then hit 15% drawdown, then close.
    assert app._handle_signal(signal("BTC", direction="LONG")) is None
    assert app._handle_signal(signal("BTC", direction="LONG")) == "duplicate_coin"
    app.client.equity = (85.0, 85.0)
    app._refresh_equity()
    app.client.prices["BTC"] = 105.0
    asyncio.run(app.risk.force_close(["BTC"]))

    files = list_record_files("testnet")
    assert len(files) == 1
    raw_text = files[0].read_text(encoding="utf-8")
    assert secret_key not in raw_text

    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    events = [r["event"] for r in records]
    for required in ("restart", "signal", "order", "fill", "refusal", "limit_change", "exit"):
        assert required in events, required

    # Entry fill and exit record share the same non-empty trade_id.
    entry_fills = [r for r in records if r["event"] == "fill" and r.get("is_entry")]
    exit_recs = [r for r in records if r["event"] == "exit"]
    assert len(entry_fills) == 1 and len(exit_recs) == 1
    assert entry_fills[0]["trade_id"] and entry_fills[0]["trade_id"] == exit_recs[0]["trade_id"]


def test_records_on_full_disk_logged_once_blocks_entries_never_blocks_exits(
    make_app, enabled_strategies, monkeypatch
):
    app = make_app()
    hold(app, position("BTC"))

    def disk_full(self, path, line):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(DecisionRecorder, "_append_line", disk_full)

        # Repeated entry attempts are blocked and disk error is logged only ONCE.
        assert app._handle_signal(signal("ETH")) == "records_unavailable"
        assert app._handle_signal(signal("SOL")) == "records_unavailable"
        assert app.client.orders == []
        assert logs(app).count("could not write decision record") == 1

        # Exits MUST NOT be stopped by a full disk!
        app.client.prices["BTC"] = 80.0
        monitor_cycle(app)
        assert app.state.positions == []
        assert exits(app) == [("BTC", "stop_loss")]

    # Once disk space returns, entries resume cleanly.
    assert app._handle_signal(signal("ETH")) is None
    assert [p.coin for p in app.state.positions] == ["ETH"]


def test_report_recomputes_independently_and_detects_discrepancy(tmp_path):
    sf = tmp_path / "state-paper.json"
    af = paper_account_path(sf)
    rec = DecisionRecorder(mode="paper", state_file=sf, fsync=False)
    rec.record("restart", extra={"starting_balance": 100.0}, timestamp=1000.0)
    rec.record_fill_once(
        "f1", coin="BTC", side="buy", size=0.5, price=100.0, fee=0.0225,
        is_entry=True, trade_id="t1", timestamp=1001.0,
    )
    rec.record_funding_once(
        "BTC:3600000", coin="BTC", usdc=-0.05, funding_rate=0.001, price=100.0, size=0.5,
        timestamp=3600.0,
    )
    rec.record_fill_once(
        "f2", coin="BTC", side="sell", size=0.5, price=110.0, fee=0.02475,
        closed_pnl=5.0, is_entry=False, trade_id="t1", timestamp=4000.0,
    )
    # Expected cash: 100 + 5.0 - 0.0225 - 0.02475 - 0.05 = 104.90275
    expected_cash = 100.0 + 5.0 - 0.0225 - 0.02475 - 0.05
    af.write_text(json.dumps({
        "starting_balance": 100.0, "cash": expected_cash,
        "positions": {}, "last_mark_prices": {},
    }))

    rep = generate_report(state_file=sf, mode="paper", account_file=af)
    assert rep.recomputed_cash == pytest.approx(expected_cash)
    assert rep.agrees_to_cent is True
    assert "Agrees to the cent:  YES" in format_report(rep)

    # Tamper with paper-account.json by $0.05 -> report must catch mismatch!
    af.write_text(json.dumps({
        "starting_balance": 100.0, "cash": expected_cash + 0.05,
        "positions": {}, "last_mark_prices": {},
    }))
    bad = generate_report(state_file=sf, mode="paper", account_file=af)
    assert bad.agrees_to_cent is False
    assert "Agrees to the cent:  NO" in format_report(bad)


# ---------------------------------------------------------------------------
# Mode validation & `hyperagent paper-reset`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_mode", ["mainnet", "live", "prod", "invalid"])
def test_invalid_mode_stops_with_clear_message(monkeypatch, capsys, bad_mode):
    monkeypatch.setattr(config, "MODE", bad_mode)
    with pytest.raises(SystemExit) as exc:
        app_module.main()
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert bad_mode in out and "paper" in out and "testnet" in out


def test_paper_reset_archives_without_deleting_and_leaves_testnet_alone(
    tmp_path, monkeypatch, capsys
):
    p_state = tmp_path / "state-paper.json"
    p_acct = tmp_path / "paper-account.json"
    p_rec = tmp_path / "records-paper-2026-12.jsonl"
    t_state = tmp_path / "state-testnet.json"
    t_rec = tmp_path / "records-testnet-2026-12.jsonl"

    for f, content in (
        (p_state, '{"address": "paper"}'),
        (p_acct, '{"cash": 88.0}'),
        (p_rec, '{"event": "restart"}\n'),
        (t_state, '{"address": "0xabc"}'),
        (t_rec, '{"event": "restart"}\n'),
    ):
        f.write_text(content)

    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(p_state))
    # Decline confirmation -> nothing moved.
    monkeypatch.setattr("builtins.input", lambda _p="": "n")
    with pytest.raises(SystemExit):
        app_module._cmd_paper_reset()
    assert p_state.is_file() and p_acct.is_file() and p_rec.is_file()

    # Confirm -> paper files archived (not deleted!), testnet untouched.
    monkeypatch.setattr("builtins.input", lambda _p="": "y")
    app_module._cmd_paper_reset()
    assert not p_state.exists() and not p_acct.exists() and not p_rec.exists()
    assert t_state.is_file() and t_rec.is_file()

    archives = list(tmp_path.glob("paper-archive-*"))
    assert len(archives) == 1
    archived_names = {p.name for p in archives[0].iterdir()}
    assert archived_names == {"state-paper.json", "paper-account.json", "records-paper-2026-12.jsonl"}
    assert (archives[0] / "paper-account.json").read_text() == '{"cash": 88.0}'


# ---------------------------------------------------------------------------
# UI: PAPER badge + starting balance + current balance on every screen
# ---------------------------------------------------------------------------


def test_paper_mode_visible_on_every_screen():
    state = AgentState(
        mode="paper",
        paper_starting_balance=100.0,
        account_value=112.34,
    )

    async def check_dash(app, pilot):
        app.query_one(DashboardScreen).refresh_data(state)
        shown = text(app.query_one("#status-bar"))
        assert "PAPER" in shown and "$100.00" in shown and "$112.34" in shown

    async def check_strategy(app, pilot):
        app.query_one(StrategyConfigScreen).refresh_state(state)
        shown = text(app.query_one("#strategy-header"))
        assert "PAPER" in shown and "$100.00" in shown and "$112.34" in shown

    async def check_journal(app, pilot):
        app.query_one(TradeJournalScreen).refresh_journal(state)
        shown = text(app.query_one("#journal-header"))
        assert "PAPER" in shown and "$100.00" in shown and "$112.34" in shown

    async def check_analytics(app, pilot):
        app.query_one(AnalyticsScreen).refresh_data(state)
        shown = text(app.query_one("#analytics-header"))
        assert "PAPER" in shown and "$100.00" in shown and "$112.34" in shown

    ui(DashboardScreen(state), check_dash)
    ui(StrategyConfigScreen(state), check_strategy)
    ui(TradeJournalScreen(state), check_journal)
    ui(AnalyticsScreen(state), check_analytics)


def test_paper_mode_state_path_never_touches_testnet(monkeypatch):
    monkeypatch.delenv("HYPERAGENT_STATE_FILE", raising=False)
    monkeypatch.setattr(config, "MODE", "testnet")
    assert state_path().name == "state-testnet.json"
    monkeypatch.setattr(config, "MODE", "paper")
    assert state_path().name == "state-paper.json"
    assert paper_account_path().name == "paper-account.json"
    assert paper_account_path().parent == state_path().parent


# ---------------------------------------------------------------------------
# Regression & mutation-catching tests (review findings A5 & B)
# ---------------------------------------------------------------------------


def test_drawdown_stop_aborts_order_in_before_send(make_app, enabled_strategies):
    """If 30% drawdown stop fires while an entry is preparing, before_send aborts it."""
    app = make_app()

    def trigger_stop_during_prepare(_coin):
        app.state.drawdown_stopped = True

    app.client.on_prepare = trigger_stop_during_prepare
    app._handle_signal(signal("BTC"))
    assert app.client.orders == []
    assert app.state.positions == []
    assert app.state.pending_entries == []


def test_position_filled_after_30pct_stop_is_immediately_closed(make_app, enabled_strategies):
    """If 30% stop fires after an order already filled on the exchange, close it at once."""
    app = make_app()

    def trigger_stop_on_fill(_coin):
        app.state.drawdown_stopped = True

    app.client.on_fill = trigger_stop_on_fill
    app._handle_signal(signal("BTC"))
    assert app.state.positions == []
    assert app.client.live == {}
    assert exits(app) == [("BTC", "drawdown_stop")]


def test_risk_booked_pnl_includes_liquidation_penalty(make_app):
    """Booked TradeRecord.pnl must deduct liquidation_penalty from exchange fills."""
    app = make_app()
    pos = position("SOL", side="long", entry=100.0)
    pos.size = 2.0
    hold(app, pos)
    app.client.live.clear()

    async def liq_fills(coin, since_ms):
        return [{
            "px": 80.0,
            "sz": 2.0,
            "closedPnl": -40.0,
            "fee": 0.072,
            "liquidation_penalty": 4.25,
            "reason": "liquidation_backstop",
            "oid": 99,
            "id": "liq-1",
            "time": int(time.time() * 1000),
        }]

    app.client.get_closing_fills = liq_fills
    asyncio.run(app.risk.sync_with_exchange())
    assert len(app.state.trade_history) == 1
    trade = app.state.trade_history[0]
    entry_fee = 100.0 * 2.0 * 0.00045
    expected_pnl = -40.0 - (entry_fee + 0.072) - 4.25
    assert trade.pnl == pytest.approx(expected_pnl)


def test_testnet_report_like_for_like_open_positions_older_trades_and_real_diff(tmp_path):
    sf = tmp_path / "state-testnet.json"
    rec = DecisionRecorder(mode="testnet", state_file=sf, fsync=False)
    t0 = 1_800_000_000.0
    rec.record("restart", extra={"starting_balance": None}, timestamp=t0)
    rec.record_fill_once(
        "e1", coin="SOL", side="buy", size=1.0, price=100.0, fee=0.045,
        is_entry=True, timestamp=t0 + 10,
    )

    # 1. Merely open position (entry fee not yet in trade_history) -> agrees!
    sf.write_text(json.dumps({"trade_history": []}))
    r_open = generate_report(state_file=sf, mode="testnet")
    assert r_open.agrees_to_cent is True
    assert r_open.cash_diff == pytest.approx(0.0)
    assert any("open-position entry fee" in n for n in r_open.notes)

    # 2. Pre-record older trade in state-testnet.json -> excluded & noted, agrees!
    sf.write_text(json.dumps({"trade_history": [{"pnl": -0.2, "exit_time": t0 - 3600}]}))
    r_old = generate_report(state_file=sf, mode="testnet")
    assert r_old.agrees_to_cent is True
    assert r_old.cash_diff == pytest.approx(0.0)
    assert any("predating the first decision record" in n for n in r_old.notes)

    # 3. Also when older trade has no exit_time field at all -> excluded, agrees!
    sf.write_text(json.dumps({"trade_history": [{"pnl": -0.2}]}))
    r_notime = generate_report(state_file=sf, mode="testnet")
    assert r_notime.agrees_to_cent is True

    # 4. Close the trade and verify exact match, then tamper -> real mismatch says NO!
    rec.record_fill_once(
        "x1", coin="SOL", side="sell", size=1.0, price=110.0, fee=0.0495,
        closed_pnl=10.0, is_entry=False, timestamp=t0 + 100,
    )
    expected_net = 10.0 - 0.045 - 0.0495
    sf.write_text(json.dumps({
        "trade_history": [
            {"pnl": -0.2, "exit_time": t0 - 3600},
            {"pnl": expected_net, "exit_time": t0 + 100},
        ]
    }))
    r_closed = generate_report(state_file=sf, mode="testnet")
    assert r_closed.agrees_to_cent is True

    sf.write_text(json.dumps({
        "trade_history": [
            {"pnl": expected_net + 0.50, "exit_time": t0 + 100},
        ]
    }))
    r_bad = generate_report(state_file=sf, mode="testnet")
    assert r_bad.agrees_to_cent is False
    assert r_bad.cash_diff == pytest.approx(-0.50)
    assert "Agrees to the cent:  NO" in format_report(r_bad)


def test_testnet_report_position_opened_before_records_and_closed_after(tmp_path):
    """Covers Round 2 J: a position already open at the first restart record and
    closed after recording began must agree with state-testnet.json (and still
    flag a real mismatch)."""
    sf = tmp_path / "state-testnet.json"
    rec = DecisionRecorder(mode="testnet", state_file=sf, fsync=False)
    rec.record(
        "restart",
        open_positions=[{
            "coin": "SOL", "side": "long", "size": 1.0,
            "entry_price": 100.0, "trade_id": "",
        }],
        timestamp=1000.0,
    )
    rec.record_fill_once(
        "x1", coin="SOL", side="sell", size=1.0, price=110.0, fee=0.05,
        timestamp=2000.0,
    )
    expected_pnl = 10.0 - 0.045 - 0.05
    sf.write_text(json.dumps({
        "trade_history": [{"pnl": expected_pnl, "exit_time": 2000.0, "entry_time": 500.0}]
    }))
    rep = generate_report(state_file=sf, mode="testnet")
    assert rep.agrees_to_cent is True
    assert rep.cash_diff == pytest.approx(0.0)
    assert any("pre-record open position" in n for n in rep.notes)

    # Real discrepancy on that trade must still be flagged as NO.
    sf.write_text(json.dumps({
        "trade_history": [{"pnl": expected_pnl - 1.0, "exit_time": 2000.0, "entry_time": 500.0}]
    }))
    bad = generate_report(state_file=sf, mode="testnet")
    assert bad.agrees_to_cent is False
    assert bad.cash_diff == pytest.approx(1.0)
