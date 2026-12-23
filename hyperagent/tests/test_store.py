import json
import os
import stat
import subprocess
import sys

import numpy as np
import pytest

from hyperagent import config
from hyperagent.core.state import (
    ActivePosition, AgentState, PendingEntry, Signal, TradeRecord,
)
from hyperagent.core.store import atomic_write, load_state, lock_state, save_state


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "0x" + "Ab" * 20)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "deep" / "state.json"


def full_state():
    sig = Signal(coin="BTC", direction="LONG", strategy="momentum", score=np.float64(80),
                 confidence="HIGH", reason="ümlaut", timestamp=1.0, trailing_stop_pct=0.02,
                 pair_id="p", bar_ts=np.int64(1_700_000_000_000))
    state = AgentState()
    state.positions = [ActivePosition(
        coin="BTC", side="long", entry_price=100.0, current_price=101.0, size=0.5,
        stop_loss_price=98.0, take_profit_price=110.0, trailing_stop_price=99.5,
        high_water_mark=101.0, signal=sig, entry_time=2.0, pair_id="p")]
    state.trade_history = [TradeRecord(
        coin="ETH", side="short", strategy="momentum", entry_price=10.0, exit_price=9.0,
        size=1.0, pnl=0.9, signal=sig, entry_time=1.0, exit_time=2.0, fees=0.1,
        exit_reason="exchange", order_id="5", fills={"7": 1.0}, unsettled=["fills"])]
    state.pending_entries = [PendingEntry(
        signal=sig, cloid="0x" + "0a" * 16, size=0.25, is_hedge=True, created_at=3.0)]
    state.daily_pnl, state.daily_date = -3.5, "2026-01-02"
    state.total_trades, state.winning_trades = 7, 4
    state.last_trade_time = {"BTC": 123.4}
    state.killed_at = 5.0
    return state


def test_round_trip(path):
    before, after = full_state(), AgentState()
    save_state(before, path)
    assert load_state(after, path) is True
    for name in ("positions", "pending_entries", "trade_history", "daily_pnl", "daily_date",
                 "total_trades", "winning_trades", "last_trade_time", "killed_at"):
        assert getattr(after, name) == getattr(before, name), name
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert os.listdir(path.parent) == ["state.json"]


def test_default_path_from_env(monkeypatch, path):
    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(path))
    save_state(full_state())
    assert path.is_file()
    assert load_state(AgentState())


def test_missing_file(path):
    assert load_state(AgentState(), path) is False


@pytest.mark.parametrize("text", ["", "{", "[]", "{}", '{"address": 5}', "\x00"])
def test_corrupt_file_is_moved_aside(path, text):
    path.parent.mkdir()
    path.write_text(text)
    state = AgentState()
    assert load_state(state, path) is False
    assert state.positions == []
    (kept,) = path.parent.iterdir()
    assert "corrupt" in kept.name and kept.read_text() == text


def test_half_valid_file_changes_nothing(path):
    save_state(full_state(), path)
    data = json.loads(path.read_text())
    del data["trade_history"][0]["entry_price"]
    path.write_text(json.dumps(data))
    state = AgentState()
    assert load_state(state, path) is False
    assert state.positions == [] and state.daily_pnl == 0


def test_other_account_is_ignored_and_not_overwritten(path, monkeypatch):
    save_state(full_state(), path)
    text = path.read_text()
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "0x" + "cd" * 20)
    state = AgentState()
    assert load_state(state, path) is False
    assert state.positions == []
    save_state(state, path)
    assert text in [p.read_text() for p in path.parent.iterdir()]


def test_address_comparison_ignores_case(path, monkeypatch):
    save_state(full_state(), path)
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "0x" + "aB" * 20)
    assert load_state(AgentState(), path)


def test_unknown_fields_are_ignored(path):
    save_state(full_state(), path)
    data = json.loads(path.read_text())
    data["positions"][0]["from_the_future"] = 1
    data["positions"][0]["signal"]["ai_reasoning"] = "x"
    path.write_text(json.dumps(data))
    assert load_state(AgentState(), path)


def test_failed_write_keeps_the_old_file(path, monkeypatch):
    save_state(full_state(), path)
    text = path.read_text()

    def fail(*a):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError):
        atomic_write(path, "new")
    assert path.read_text() == text
    assert os.listdir(path.parent) == ["state.json"]


def test_file_without_the_newer_fields_still_loads(path):
    save_state(full_state(), path)
    data = json.loads(path.read_text())
    del data["pending_entries"], data["killed_at"], data["trade_history"][0]["unsettled"]
    path.write_text(json.dumps(data))
    state = AgentState()
    assert load_state(state, path)
    assert len(state.positions) == 1 and state.pending_entries == []


def test_one_holder_per_state_file(path, tmp_path):
    first = lock_state(path)
    assert first is not None
    assert lock_state(path) is None
    alias = tmp_path / "alias.json"  # the same file under another name
    path.touch()
    alias.symlink_to(path)
    assert lock_state(alias) is None
    assert lock_state(tmp_path / "other.json") is not None
    first.close()
    assert lock_state(path) is not None


def test_lock_dies_with_its_process(path):
    code = (
        "import sys; from hyperagent.core.store import lock_state\n"
        "held = lock_state(sys.argv[1]); print(held is not None, flush=True); sys.stdin.read()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        assert child.stdout.readline().strip() == "True"
        assert lock_state(path) is None
    finally:
        child.kill()
        child.communicate()
    assert lock_state(path) is not None
