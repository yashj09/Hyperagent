"""Orchestration tests: entries, exits, reconciliation, restart."""

import asyncio
import importlib
import logging
import threading
import time
from dataclasses import replace

import pytest

from hyperagent import app as app_module
from hyperagent import config
from hyperagent.core import risk as risk_module
from hyperagent.core.client import TradeResult
from hyperagent.core.state import (
    ActivePosition, AgentState, PendingEntry, Signal, TickDiagnostics, TradeRecord,
)
from hyperagent.core.store import load_state, lock_state, save_state
from hyperagent.tui.screens.reconcile_modal import ReconcileModal

KEY = "0x" + "11" * 32
KEY_ADDRESS = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
real_sleep = app_module.HyperAgentApp._interruptible_sleep


def result(price=0.0, size=0.0, error=None, already_flat=False):
    return TradeResult(
        success=size > 0, order_id=None, executed_price=price, executed_size=size,
        error_message=error, timestamp=time.time(), already_flat=already_flat,
    )


class FakeClient:
    """A tiny exchange: orders fill at self.prices unless told otherwise."""

    def __init__(self):
        self.info = None
        self.address = None
        self.clock_offset = 0.0
        self.prices = {"BTC": 100.0, "ETH": 10.0, "SOL": 5.0}
        self.mainnet = {"BTC": 200.0, "ETH": 20.0, "SOL": 10.0}
        self.live = {}
        self.orders = []
        self.closed = []
        self.cancelled = []
        self.reject = set()
        self.lost_reply = set()  # the order fills, but nobody tells us
        self.never_arrives = set()  # the order is lost on its way out
        self.fill_ratio = {}
        self.fills = {}  # cloid -> result
        self.on_prepare = lambda coin: None  # metadata and leverage calls
        self.on_fill = lambda coin: None
        self.open_orders = []
        self.close_fails = False
        self.stops = []  # coins with a native stop-loss
        self.stop_ok = True
        self.down = False
        self.prices_down = False
        self.mainnet_429 = False
        self.meta_calls = 0
        self.universe = ("BTC",)
        self.equity = (1000.0, 900.0)

    def format_size(self, size, coin="BTC"):
        return round(size, 5)

    def _check(self):
        if self.down:
            raise RuntimeError("exchange unavailable")

    async def get_open_positions(self):
        self._check()
        return dict(self.live)

    async def get_equity(self):
        self._check()
        return self.equity

    async def get_exchange_prices(self):
        if self.prices_down:
            raise RuntimeError("no prices")
        return dict(self.prices)

    async def get_prices(self):
        if self.mainnet_429:
            raise RuntimeError("HL rate-limited (429) — backing off 60s")
        return dict(self.mainnet)

    async def get_meta_and_asset_ctxs(self):
        self.meta_calls += 1
        ctx = {"funding": "0.001", "openInterest": "5"}
        return [{"universe": [{"name": c} for c in self.universe]}, [ctx] * len(self.universe)]

    async def tradeable_coins(self):
        return set(self.prices)

    async def place_market_order(self, coin, side, size, cloid=None, before_send=None):
        self.on_prepare(coin)
        if aborted := before_send and before_send():
            return result(error=aborted)
        self.orders.append((coin, side, size))
        if coin in self.never_arrives:
            raise RuntimeError("connection reset")
        if coin in self.reject:
            return result(error="rejected")
        price, size = self.prices[coin], size * self.fill_ratio.get(coin, 1.0)
        self.live[coin] = {"szi": size if side == "buy" else -size, "entry_px": price}
        self.fills[cloid] = result(price, size)
        self.on_fill(coin)
        if coin in self.lost_reply:
            raise RuntimeError("read timed out")
        return self.fills[cloid]

    async def resolve_entry(self, coin, cloid, created_at, is_buy):
        self._check()
        return self.fills.get(cloid)

    async def place_trigger_order(self, coin, side, size, trigger_price, is_tp=False):
        if not self.stop_ok:
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "no"}]}}}
        if not is_tp:
            self.stops.append(coin)
        self.arm(coin, side, size, trigger_price, is_tp)
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 1}}]}}}

    def arm(self, coin, side, size, trigger_price, is_tp=False):
        self.open_orders.append({
            "coin": coin, "side": "B" if side == "buy" else "A", "sz": str(size),
            "origSz": str(size), "oid": len(self.open_orders) + 1, "isTrigger": True,
            "reduceOnly": True, "triggerPx": str(trigger_price), "limitPx": str(trigger_price),
            "orderType": "Take Profit Market" if is_tp else "Stop Market",
        })

    async def get_open_orders(self):
        self._check()
        return list(self.open_orders)

    async def get_funding(self, coin, since_ms, until_ms):
        return 0.0

    async def get_closing_fills(self, coin, since_ms):
        return []

    async def close_position(self, coin):
        if self.close_fails:
            return result(error="close rejected")
        if coin not in self.live:
            return result(already_flat=True)
        pos = self.live.pop(coin)
        self.closed.append(coin)
        return result(self.prices[coin], abs(pos["szi"]))

    async def cancel_all_orders(self, coin, oids=None):
        self.cancelled.append(coin)
        self.open_orders = [
            o for o in self.open_orders
            if o["coin"] != coin or (oids is not None and o["oid"] not in oids)
        ]
        return True


def record(pos, exit_price, reason="x"):
    return TradeRecord(
        coin=pos.coin, side=pos.side, strategy=pos.signal.strategy,
        entry_price=pos.entry_price, exit_price=exit_price, size=pos.size, pnl=1.0,
        signal=pos.signal, entry_time=pos.entry_time, exit_time=time.time(),
        exit_reason=reason,
    )


def signal(coin="BTC", direction="LONG", **kw):
    return Signal(coin=coin, direction=direction, strategy=kw.pop("strategy", "stub"),
                  score=75, confidence="HIGH", reason="test", **kw)


def pair_signal():
    return signal("BTC", "LONG", hedge_coin="ETH", hedge_direction="SHORT", pair_id="pair-1")


def position(coin="BTC", side="long", entry=100.0, sig=None, pair_id=None):
    return ActivePosition(
        coin=coin, side=side, entry_price=entry, current_price=entry, size=1.0,
        stop_loss_price=entry * 0.9, take_profit_price=entry * 1.2,
        trailing_stop_price=entry * 0.95, high_water_mark=entry,
        signal=sig or signal(coin), entry_time=time.time(), pair_id=pair_id,
    )


class StubStrategy:
    """Offers its signals best first, like a real one: never a skipped coin."""

    def __init__(self, *sigs, exit_reason=None):
        self.sigs, self.exit_reason = sigs, exit_reason

    def begin_tick(self, name):
        return TickDiagnostics(strategy=name)

    async def generate_signal(self, state):
        for sig in self.sigs:
            if sig.coin not in state.skip_coins:
                return replace(sig, timestamp=time.time())
        return None

    async def should_exit(self, pos, state):
        return self.exit_reason


async def no_regimes(self, state):
    pass


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    client = FakeClient()
    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(app_module, "HyperLiquidClient", lambda **kw: client)
    monkeypatch.setattr(app_module.RegimeDetector, "update", no_regimes)
    sleeps = []

    def short_sleep(self, seconds, step=1.0):
        sleeps.append(seconds)
        time.sleep(0.02)

    monkeypatch.setattr(app_module.HyperAgentApp, "_interruptible_sleep", short_sleep)
    monkeypatch.setattr(app_module, "ACCOUNT_SYNC_INTERVAL", 0)
    monkeypatch.setattr(risk_module, "CLOSE_RETRY_MIN_SEC", 0)

    def make(ready=True):
        app = app_module.HyperAgentApp()
        app.sleeps = sleeps
        if ready:
            app.state.is_running = True
            app._account_cycle()
        return app

    make.client = client
    return make


def hold(app, *positions):
    """Positions known to both the app and the exchange."""
    app.state.positions = list(positions)
    app.client.live = {
        p.coin: {"szi": p.size if p.side == "long" else -p.size, "entry_px": p.entry_price}
        for p in positions
    }
    for p in positions:
        app.client.arm(p.coin, "sell" if p.side == "long" else "buy", p.size, p.stop_loss_price)


def monitor_cycle(app):
    app._stop_monitor_cycle()
    app._join_closers()


def exits(app):
    return [(t.coin, t.exit_reason) for t in app.state.trade_history]


def rejections(app):
    return [r.reason for r in app.state.rejected_signals]


def logs(app):
    return "\n".join(app.state.log_lines)


async def until(condition, timeout=5.0):
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


# ---------------------------------------------------------------------------
# Entry gates
# ---------------------------------------------------------------------------

def test_entry_opens_protected_position_sized_on_exchange_price(make_app, enabled_strategies):
    app = make_app()
    app._handle_signal(signal())
    (pos,) = app.state.positions
    # $50 at the testnet price of 100, not the mainnet price of 200.
    assert (pos.coin, pos.size, pos.entry_price) == ("BTC", 0.5, 100.0)
    assert app.client.stops == ["BTC"]


def _untracked(app):
    app.state.untracked_coins = {"ETH"}


def _ignored(app):
    app.state.reconciliation_ignored = {"ETH"}


def _unlisted(app):
    del app.client.prices["ETH"]


def _open(app):
    app.state.positions.append(position("ETH", "short", 10.0))


@pytest.mark.parametrize("setup,reason", [
    (_untracked, "untracked_position"),
    (_ignored, "untracked_position"),
    (_unlisted, "not_tradeable"),
    (_open, "duplicate_coin"),
])
@pytest.mark.parametrize("sig", [signal("ETH"), pair_signal()], ids=["primary", "hedge"])
def test_entry_refused_for_unsafe_coin(make_app, enabled_strategies, setup, reason, sig):
    app = make_app()
    setup(app)
    app._handle_signal(sig)
    assert app.client.orders == []
    assert rejections(app) == [reason]


@pytest.mark.parametrize("closed", [False, True])
def test_one_trade_per_bar_and_coin(make_app, enabled_strategies, closed):
    app = make_app()
    first = position("BTC", sig=signal("BTC", bar_ts=1000))
    if closed:
        app.state.trade_history.append(record(first, 101.0))
        app._handle_signal(signal("BTC", bar_ts=1000))
        assert rejections(app) == ["bar_already_traded"]
        app._handle_signal(signal("ETH", bar_ts=1000))
        app._handle_signal(signal("BTC", bar_ts=2000))
        assert [o[0] for o in app.client.orders] == ["ETH", "BTC"]
    else:
        app.state.positions.append(first)
        app._handle_signal(signal("BTC", bar_ts=1000))
        assert app.client.orders == []


def test_pair_needs_two_free_position_slots(make_app, enabled_strategies):
    app = make_app()
    config.MAX_CONCURRENT_POSITIONS = 2
    app.state.positions.append(position("SOL", entry=5.0))
    app._handle_signal(pair_signal())
    assert app.client.orders == []
    assert rejections(app) == ["max_positions"]
    app._handle_signal(signal("BTC"))
    assert len(app.state.positions) == 2


def test_signal_generated_before_stop_is_not_traded(make_app, enabled_strategies):
    app = make_app()
    app.state.is_running = False
    app._handle_signal(signal())
    assert app.client.orders == []


def test_entries_stop_when_sync_goes_stale(make_app, enabled_strategies):
    app = make_app()
    app._last_sync -= app_module.MAX_SYNC_AGE + 1
    app._handle_signal(signal())
    assert app.client.orders == []
    assert rejections(app) == ["not_synced"]


@pytest.mark.parametrize("offset,log", [(37, "37s ahead"), (-12, "12s behind"), (None, "its time")])
def test_wrong_clock_blocks_entries_and_says_so(make_app, enabled_strategies, offset, log):
    app = make_app()
    app.client.clock_offset = offset
    for _ in range(2):
        app._account_cycle()
        app._handle_signal(signal())
    assert app.client.orders == [] and set(rejections(app)) == {"clock_offset"}
    assert logs(app).count(log) == 1
    app.client.clock_offset = 9.0
    app._account_cycle()
    app._handle_signal(signal())
    assert len(app.state.positions) == 1


def test_rejected_order_is_not_resent_every_tick(make_app, enabled_strategies):
    app = make_app()
    app.client.reject = {"BTC"}
    app._handle_signal(signal())
    app._handle_signal(signal())
    assert len(app.client.orders) == 1
    assert rejections(app) == ["cooldown"]


def test_fill_with_lost_reply_is_tracked_at_once(make_app, enabled_strategies):
    app = make_app()
    app.client.lost_reply = {"BTC"}
    app._handle_signal(signal("BTC", "SHORT"))
    (pos,) = app.state.positions
    assert (pos.side, pos.size, pos.entry_price) == ("short", 0.5, 100.0)
    assert app.client.stops == ["BTC"]
    assert app.state.pending_entries == []


def test_order_lost_together_with_the_network_is_settled_later(make_app, enabled_strategies):
    app = make_app()
    app.client.lost_reply = {"BTC"}
    app.client.on_fill = lambda coin: setattr(app.client, "down", True)
    app._handle_signal(signal("BTC", stop_loss_pct=0.05))
    app._handle_signal(signal("ETH"))
    for _ in range(3):
        app._account_cycle()
    assert app.state.positions == []
    assert rejections(app) == ["pending_entry"]
    assert logs(app).count("BTC order is unknown") == 1
    assert logs(app).count("could not sync") == 1

    app.client.down = False
    app._account_cycle()
    (pos,) = app.state.positions
    assert (pos.coin, pos.size, pos.stop_loss_price) == ("BTC", 0.5, 95.0)
    assert app.client.stops == ["BTC"]
    assert app.state.untracked_coins == set() and app.state.pending_entries == []
    app._handle_signal(signal("ETH"))
    assert len(app.state.positions) == 2


def test_order_that_never_arrived_is_forgotten(make_app, enabled_strategies):
    app = make_app()
    app.client.never_arrives = {"BTC"}
    app.client.on_prepare = lambda coin: setattr(app.client, "down", coin == "BTC")
    app._handle_signal(signal("BTC"))
    assert len(app.state.pending_entries) == 1
    app.client.down = False
    app._account_cycle()
    assert app.state.pending_entries == [] and app.state.positions == []
    app._handle_signal(signal("BTC"))
    app._handle_signal(signal("ETH"))
    assert rejections(app) == ["cooldown"]
    assert [p.coin for p in app.state.positions] == ["ETH"]


@pytest.mark.parametrize("filled", [True, False])
def test_lost_hedge_reply(make_app, enabled_strategies, filled):
    app = make_app()
    app.client.lost_reply = {"ETH"} if filled else set()
    app.client.never_arrives = set() if filled else {"ETH"}
    app.client.on_prepare = lambda coin: setattr(app.client, "down", coin == "ETH")
    app._handle_signal(pair_signal())
    app._run_strategy_exits()
    # Closing the primary now could leave the hedge alone a moment later.
    assert [p.coin for p in app.state.positions] == ["BTC"]

    app.client.down = False
    app._account_cycle()
    app._run_strategy_exits()
    if filled:
        assert [(p.coin, p.pair_id) for p in app.state.positions] == [
            ("BTC", "pair-1"), ("ETH", "pair-1")]
        assert app.client.stops == ["BTC", "ETH"]
    else:
        assert app.state.positions == []
        assert exits(app) == [("BTC", "hedge_missing")]


def test_primary_does_not_wait_forever_for_its_hedge(make_app):
    app = make_app()
    hold(app, position("BTC", pair_id="pair-1"))
    app.state.pending_entries = [PendingEntry(
        signal=signal("ETH", "SHORT", pair_id="pair-1"), cloid="0x1", size=1.0,
        is_hedge=True, created_at=time.time() - app_module.MAX_HEDGE_WAIT - 1)]
    app._run_strategy_exits()
    assert exits(app) == [("BTC", "hedge_missing")]


@pytest.mark.parametrize("filled", [True, False])
def test_killed_between_order_and_reply(make_app, enabled_strategies, filled):
    """The state file must already know the order when it leaves."""
    app = make_app()
    app.client.never_arrives = set() if filled else {"BTC"}

    class Killed(BaseException):
        pass

    def kill(coin):
        raise Killed

    app.client.on_fill = kill
    try:
        app._handle_signal(signal("BTC", trailing_stop_pct=0.03))
    except Killed:
        pass
    if not filled:  # the old process never learned about it either
        app.client.fills.clear()
    app.client.on_fill = lambda coin: None

    again = make_app(ready=False)
    again.state.is_running = True
    assert len(again.state.pending_entries) == (1 if filled else 0)
    again._handle_signal(signal("ETH"))
    assert len(app.client.orders) == 1  # nothing before the first sync
    again._account_cycle()
    assert [p.coin for p in again.state.positions] == (["BTC"] if filled else [])
    assert again.client.stops == (["BTC"] if filled else [])
    if filled:
        assert again.state.positions[0].trailing_stop_price == pytest.approx(97.0)
        assert again.state.untracked_coins == set()


# ---------------------------------------------------------------------------
# Last checks before an order leaves
# ---------------------------------------------------------------------------

def _stop(app):
    app.state.is_running = False


def _quit(app):
    app._shutting_down = True


@pytest.mark.parametrize("when", ["prices", "leverage"])
@pytest.mark.parametrize("press", [_stop, _quit])
def test_no_order_after_stop_or_quit(make_app, enabled_strategies, monkeypatch, press, when):
    app = make_app()
    if when == "leverage":
        app.client.on_prepare = lambda coin: press(app)
    else:
        async def prices():
            press(app)
            return dict(app.client.prices)
        monkeypatch.setattr(app.client, "get_exchange_prices", prices)
    app._handle_signal(signal())
    assert app.client.orders == [] and app.state.positions == []
    assert app.state.pending_entries == []


def test_no_order_on_an_old_signal(make_app, enabled_strategies):
    app = make_app()
    app._handle_signal(signal(timestamp=time.time() - app_module.MAX_SIGNAL_AGE - 1))
    assert app.client.orders == []


def test_stop_does_not_leave_half_a_pair(make_app, enabled_strategies):
    app = make_app()
    app.client.on_fill = lambda coin: _stop(app)
    app._handle_signal(pair_signal())
    assert [p.coin for p in app.state.positions] == ["BTC", "ETH"]


def test_hedge_is_not_sent_if_primary_is_gone(make_app, enabled_strategies):
    app = make_app()

    def prepare(coin):
        if coin == "ETH":
            app.state.positions = []
    app.client.on_prepare = prepare
    app._handle_signal(pair_signal())
    assert [o[0] for o in app.client.orders] == ["BTC"]


@pytest.mark.parametrize("full_from", ["start", "send"])
def test_disk_full_blocks_entries(make_app, enabled_strategies, monkeypatch, full_from):
    app = make_app()

    def fail(state):
        raise OSError("No space left on device")

    def fill_disk(coin=None):
        monkeypatch.setattr(app_module, "save_state", fail)
    if full_from == "start":
        fill_disk()
        app.state.last_trade_time["SOL"] = 1.0  # something new to save
    else:
        app.client.on_prepare = fill_disk
    app._handle_signal(signal("BTC"))
    app._handle_signal(signal("ETH"))
    assert app.client.orders == []
    assert app.state.pending_entries == []
    assert rejections(app)[-1] == "state_not_saved"
    assert logs(app).count("could not save state") == 1

    monkeypatch.setattr(app_module, "save_state", save_state)
    app.client.on_prepare = lambda coin: None
    app._handle_signal(signal("ETH"))
    assert [p.coin for p in app.state.positions] == ["ETH"]


# ---------------------------------------------------------------------------
# One tick
# ---------------------------------------------------------------------------

def tick(app, *sigs):
    app._strategy_tick("stub", StubStrategy(*sigs))
    return [o[0] for o in app.client.orders]


def test_next_best_coin_trades_in_the_same_tick(make_app, enabled_strategies, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.risk, "check_correlation_guard", lambda coin, _: coin != "BTC")
    app.state.untracked_coins = {"ETH"}
    assert tick(app, signal("BTC"), signal("ETH"), signal("SOL")) == ["SOL"]
    assert rejections(app) == ["correlation", "untracked_position"]
    assert logs(app).count("[TICK") == 1
    assert app.state.silent_tick_count == 0


def test_unlisted_coin_does_not_hide_the_next_one(make_app, enabled_strategies):
    app = make_app()
    del app.client.prices["BTC"]
    assert tick(app, signal("BTC"), signal("ETH")) == ["ETH"]
    assert rejections(app) == []
    app.client.prices["BTC"] = 100.0
    assert tick(app, signal("BTC")) == ["ETH", "BTC"]  # listed again


def test_account_wide_refusal_ends_the_tick(make_app, enabled_strategies):
    app = make_app()
    app.state.daily_pnl = -1000.0
    assert tick(app, signal("BTC"), signal("ETH")) == []
    assert rejections(app) == ["daily_loss_or_maxpos"]


def test_stubborn_strategy_cannot_loop_forever(make_app, enabled_strategies):
    app = make_app()
    app.state.untracked_coins = {"BTC"}
    strategy = StubStrategy()

    async def always_btc(state):
        return signal("BTC")
    strategy.generate_signal = always_btc
    app._strategy_tick("stub", strategy)
    assert len(rejections(app)) <= len(config.MONITORED_ASSETS) + 1


# ---------------------------------------------------------------------------
# Failure handling after a fill
# ---------------------------------------------------------------------------

def test_position_without_native_stop_is_closed_and_retried(make_app, enabled_strategies):
    app = make_app()
    app.client.stop_ok = False
    app.client.close_fails = True
    app._handle_signal(signal())
    assert len(app.state.positions) == 1  # still open, so still tracked
    assert exits(app) == []

    app.client.close_fails = False
    monitor_cycle(app)
    assert app.state.positions == []
    assert exits(app) == [("BTC", "no_native_stop")]


def test_failed_hedge_unwinds_primary_through_risk(make_app, enabled_strategies):
    app = make_app()
    app.client.reject = {"ETH"}
    app.client.close_fails = True
    app._handle_signal(pair_signal())
    assert [p.coin for p in app.state.positions] == ["BTC"]
    assert exits(app) == []

    app.client.close_fails = False
    monitor_cycle(app)
    assert app.state.positions == []
    assert exits(app) == [("BTC", "hedge_failed")]


def test_undersized_hedge_sends_no_order(make_app, enabled_strategies, monkeypatch):
    app = make_app()
    real = app.risk.calculate_position_size
    monkeypatch.setattr(app.risk, "calculate_position_size",
                        lambda coin, *a: 0.0 if coin == "ETH" else real(coin, *a))
    app._handle_signal(pair_signal())
    assert app.client.orders == []


def test_pair_opens_both_legs(make_app, enabled_strategies):
    app = make_app()
    app._handle_signal(pair_signal())
    assert [(p.coin, p.side, p.pair_id) for p in app.state.positions] == [
        ("BTC", "long", "pair-1"), ("ETH", "short", "pair-1")]
    assert app.client.stops == ["BTC", "ETH"]


def test_hedge_is_closed_if_primary_vanished_meanwhile(make_app, enabled_strategies):
    app = make_app()

    def filled(coin):
        if coin == "ETH":  # primary stopped out while the hedge is on its way
            app.state.positions = []
    app.client.on_fill = filled
    app._handle_signal(pair_signal())
    assert app.state.positions == []
    assert app.client.closed == ["ETH"]


@pytest.mark.parametrize("ratio,kept", [(0.2, False), (0.89, False), (0.91, True)])
@pytest.mark.parametrize("lost", [False, True], ids=["reply", "settled later"])
def test_partly_filled_hedge(make_app, enabled_strategies, ratio, kept, lost):
    app = make_app()
    app.client.fill_ratio = {"ETH": ratio}
    if lost:
        app.client.lost_reply = {"ETH"}
        app.client.on_prepare = lambda coin: setattr(app.client, "down", coin == "ETH")
    app._handle_signal(pair_signal())
    if lost:
        app.client.down = False
        app._account_cycle()
    if kept:
        assert len(app.state.positions) == 2 and exits(app) == []
    else:
        assert app.state.positions == [] and app.client.live == {}
        assert sorted(exits(app)) == [("BTC", "hedge_failed"), ("ETH", "hedge_failed")]


# ---------------------------------------------------------------------------
# Exits
# ---------------------------------------------------------------------------

def test_strategy_exit_uses_the_opening_strategy(make_app):
    app = make_app()
    app.strategies = {"a": StubStrategy(exit_reason="mean reverted"), "b": StubStrategy()}
    hold(app, position("BTC", sig=signal("BTC", strategy="a")),
         position("ETH", sig=signal("ETH", strategy="b")),
         position("SOL", sig=signal("SOL", strategy="adopted")))
    app._run_strategy_exits()
    assert exits(app) == [("BTC", "mean reverted")]


def test_one_failing_exit_check_does_not_block_the_others(make_app):
    app = make_app()
    broken = StubStrategy()
    broken.should_exit = None
    app.strategies = {"a": broken, "b": StubStrategy(exit_reason="done")}
    hold(app, position("BTC", sig=signal("BTC", strategy="a")),
         position("ETH", sig=signal("ETH", strategy="b")))
    app._run_strategy_exits()
    assert app.client.closed == ["ETH"]


def test_leg_without_its_pair_is_closed(make_app):
    app = make_app()
    hold(app, position("BTC", pair_id="pair-1"))
    app._run_strategy_exits()
    assert exits(app) == [("BTC", "hedge_missing")]


# ---------------------------------------------------------------------------
# Stop monitor, equity
# ---------------------------------------------------------------------------

def test_stop_monitor_marks_to_exchange_and_warns_once_per_outage(make_app, monkeypatch):
    app = make_app()
    now = [time.monotonic()]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: now[0])
    app.state.positions = [position("BTC")]
    app.client.prices["BTC"] = 103.0
    app._stop_monitor_cycle()
    assert app.state.positions[0].current_price == 103.0

    for _ in range(2):
        app.client.prices_down = True
        app._stop_monitor_cycle()
        assert "BLIND" not in logs(app)
        for _ in range(3):
            now[0] += 31
            app._stop_monitor_cycle()
        assert logs(app).count("BLIND") == 1
        app.client.prices_down = False
        app._stop_monitor_cycle()
        app.state.log_lines.clear()


def test_sleep_ignores_a_clock_set_back(make_app, monkeypatch):
    app = make_app()
    ticks = [1000.0]
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        ticks[0] += seconds
        assert len(slept) < 20, "overslept"

    monkeypatch.setattr(app_module.time, "sleep", sleep)
    monkeypatch.setattr(app_module.time, "monotonic", lambda: ticks[0])
    monkeypatch.setattr(app_module.time, "time", lambda: 1e9 - 3600 * bool(slept) + ticks[0])
    real_sleep(app, 5)
    assert sum(slept) == pytest.approx(5)
    app._shutting_down = True
    real_sleep(app, 5)
    assert sum(slept) == pytest.approx(5)


def test_clock_set_back_does_not_hide_a_dead_sync(make_app, enabled_strategies, monkeypatch):
    app = make_app()
    real_time, real_monotonic = time.time, time.monotonic
    monkeypatch.setattr(app_module.time, "time", lambda: real_time() - 3600)
    monkeypatch.setattr(app_module.time, "monotonic",
                        lambda: real_monotonic() + app_module.MAX_SYNC_AGE + 1)
    app._handle_signal(signal())
    assert rejections(app) == ["not_synced"]


def test_held_order_lock_does_not_delay_stops_or_kill(make_app):
    app = make_app()
    hold(app, position("BTC"), position("ETH", entry=10.0))
    app.client.prices["BTC"] = 50.0
    with app._order_lock:
        monitor = threading.Thread(target=monitor_cycle, args=(app,), daemon=True)
        monitor.start()
        monitor.join(5)
        assert not monitor.is_alive()
        assert exits(app) == [("BTC", "stop_loss")]

        async def kill():
            async with app.run_test():
                app._on_kill_confirmed_all(False)
                app._on_kill_confirmed_all(True)
                await until(lambda: not app.state.positions)
                app._shutting_down = True  # the sync worker waits for the lock
                app._order_lock.release()
        asyncio.run(kill())
        app._order_lock.acquire()
    assert exits(app)[1:] == [("ETH", "manual")]


def kill(app):
    """The kill switch, start to end, while the caller may be in the middle of an entry."""
    worker = threading.Thread(target=type(app)._run_force_close.__wrapped__, args=(app,))
    worker.start()
    worker.join(5)
    assert not worker.is_alive()


@pytest.mark.parametrize("sig", [signal, pair_signal])
def test_kill_aborts_an_entry_that_is_not_sent_yet(make_app, enabled_strategies, sig):
    app = make_app()
    app.client.on_prepare = lambda coin: kill(app)
    app._handle_signal(sig())
    assert app.client.orders == [] and app.state.pending_entries == []
    app.client.on_prepare = lambda coin: None
    app._handle_signal(signal("SOL", timestamp=time.time() + 1))  # only older signals
    assert [p.coin for p in app.state.positions] == ["SOL"]


@pytest.mark.parametrize("sig", [signal, pair_signal])
def test_kill_closes_an_entry_that_lands_after_it(make_app, enabled_strategies, sig):
    app = make_app()
    app.client.on_fill = lambda coin: kill(app)  # filled, but the reply is not here yet
    app._handle_signal(sig())
    assert [o[0] for o in app.client.orders] == ["BTC"]
    assert app.client.live == {} and exits(app) == [("BTC", "manual")]


def test_kill_that_cannot_close_a_late_entry_protects_and_retries_it(make_app, enabled_strategies):
    app = make_app()
    app.client.close_fails = True
    app.client.on_fill = lambda coin: kill(app)
    app._handle_signal(pair_signal())
    assert [p.coin for p in app.state.positions] == ["BTC"] and app.client.stops == ["BTC"]
    app.client.close_fails = False
    monitor_cycle(app)
    assert app.client.live == {} and app.state.positions == []


def test_kill_reaches_an_unsettled_entry_even_after_a_restart(make_app, enabled_strategies):
    app = make_app()
    app.client.lost_reply = {"BTC"}
    app.client.on_fill = lambda coin: setattr(app.client, "down", True)
    app._handle_signal(signal())
    kill(app)
    app.client.down = False
    again = make_app()
    assert exits(again) == [("BTC", "manual")] and app.client.live == {}


def test_hanging_close_delays_neither_other_stops_nor_is_it_lost_on_quit(make_app, monkeypatch):
    app = make_app()
    hold(app, position("BTC"), position("ETH", entry=10.0))
    hangs, go_on, close = threading.Event(), threading.Event(), app.client.close_position

    async def close_position(coin):
        if coin == "BTC":
            hangs.set()
            assert go_on.wait(5)
        return await close(coin)
    monkeypatch.setattr(app.client, "close_position", close_position)
    app.client.prices["BTC"] = 50.0

    async def run():
        async with app.run_test():
            await until(hangs.is_set)
            app.client.prices["ETH"] = 5.0
            await until(lambda: exits(app) == [("ETH", "stop_loss")])
            assert logs(app).count("[STOP-LOSS TRIGGERED] BTC") == 1
            threading.Timer(0.3, go_on.set).start()
    asyncio.run(run())  # returns when the worker threads have finished
    assert exits(app) == [("ETH", "stop_loss"), ("BTC", "stop_loss")]
    saved = AgentState()
    assert load_state(saved) and saved.positions == []


def test_kill_switch_gets_a_thread_on_a_single_core_machine(make_app, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 1)
    app = make_app(ready=False)
    hold(app, position("BTC"))

    async def run():
        async with app.run_test():
            await until(lambda: app._last_sync)
            app._on_kill_confirmed_all(True)
            try:
                await until(lambda: not app.state.positions, timeout=3)
            finally:
                app._shutting_down = True
    asyncio.run(run())
    assert exits(app) == [("BTC", "manual")]


def test_missing_price_for_one_held_coin_is_an_outage(make_app):
    app = make_app()
    app.state.positions = [position("BTC"), position("DOGE")]
    app._prices_ok_at -= 31
    app._stop_monitor_cycle()
    assert "no price for DOGE" in logs(app)


def test_equity_curve_is_exchange_equity_and_skips_unknown(make_app):
    app = make_app()
    app.state.positions = [position("BTC")]
    app.state.positions[0].unrealized_pnl = 50.0
    app.state.daily_pnl = 70.0
    app.state.equity_history.clear()
    app._refresh_equity()
    assert [e for _, e in app.state.equity_history] == [1000.0]
    assert app.state.available_margin == 900.0

    app.client.down = True
    app._refresh_equity()
    assert len(app.state.equity_history) == 1
    assert app.state.account_value == 0.0


# ---------------------------------------------------------------------------
# Adoption
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("szi,price", [(1.0, 80.0), (1.0, 130.0), (-1.0, 130.0), (-1.0, 80.0)])
def test_adopting_past_stop_or_target_does_not_trigger_at_once(make_app, szi, price):
    app = make_app()
    app._adopt_position("BTC", {"szi": szi, "entry_px": 100.0}, price)
    (pos,) = app.state.positions
    levels = (pos.stop_loss_price, price, pos.take_profit_price)
    assert list(levels) == sorted(levels, reverse=szi < 0)
    assert app.client.stops == ["BTC"]


# ---------------------------------------------------------------------------
# The real app, headless
# ---------------------------------------------------------------------------

def test_no_entry_before_first_successful_sync(make_app, enabled_strategies):
    app = make_app(ready=False)
    app.client.down = True
    app.strategies = {app.state.active_strategy: StubStrategy(signal())}

    async def run():
        async with app.run_test():
            app.state.is_running = True
            await until(lambda: rejections(app).count("not_synced") >= 2)
            assert app.client.orders == []
            assert "could not sync with the exchange" in logs(app)
            app.client.down = False  # workers must have survived the outage
            await until(lambda: app.state.positions)

    asyncio.run(run())


def test_exits_run_while_stopped_and_mainnet_prices_never_mark_positions(make_app):
    app = make_app(ready=False)
    config.STRATEGY_POLL_INTERVAL = 0
    strategy = StubStrategy()
    app.strategies = {"stub": strategy}
    hold(app, position("BTC"))
    seen = set()

    async def run():
        async with app.run_test():
            await until(lambda: app.sleeps.count(config.PRICE_POLL_INTERVAL) > 3)
            for _ in range(10):
                seen.add(app.state.positions[0].current_price)
                await asyncio.sleep(0.01)
            assert app.state.prices["BTC"] == 200.0
            strategy.exit_reason = "signal gone"
            await until(lambda: not app.state.positions)

    asyncio.run(run())
    assert not app.state.is_running
    assert seen == {100.0}
    assert app.client.meta_calls == 1
    assert app.state.funding_rates == {"BTC": 0.001}


def test_blocked_ui_does_not_block_the_stop_monitor(make_app, monkeypatch):
    app = make_app(ready=False)
    hold(app, position("BTC"))
    cycles, flashes = [], []
    cycle = app._stop_monitor_cycle
    monkeypatch.setattr(app, "_stop_monitor_cycle", lambda: (cycle(), cycles.append(1)))
    monkeypatch.setattr(app_module.DashboardScreen, "flash_stop_loss",
                        lambda self: flashes.append(1))

    async def run():
        async with app.run_test():
            await until(lambda: cycles)
            app.client.prices["BTC"] = 50.0
            deadline = time.time() + 3
            while app.state.positions and time.time() < deadline:
                time.sleep(0.01)  # blocks the UI loop, on purpose
            done = len(cycles)
            while len(cycles) < done + 3 and time.time() < deadline:
                time.sleep(0.01)
            assert len(cycles) >= done + 3
            app._refresh_display()
            app._refresh_display()

    asyncio.run(run())
    assert exits(app) == [("BTC", "stop_loss")]
    assert flashes == [1]


def test_switched_off_coins_leave_no_stale_data_but_held_ones_stay_fresh(make_app, monkeypatch):
    monkeypatch.setattr(app_module, "META_POLL_INTERVAL", 0)
    config.MONITORED_ASSETS = ["BTC", "ETH"]
    app = make_app(ready=False)
    app.client.universe = ("BTC", "ETH", "SOL")
    held = position("ETH", entry=10.0)

    async def run():
        async with app.run_test():
            await until(lambda: set(app.state.funding_rates) == {"BTC", "ETH"})
            hold(app, held)
            config.MONITORED_ASSETS = []
            await until(lambda: set(app.state.funding_rates) == {"ETH"})
            assert set(app.state.prices) == set(app.state.open_interest) == {"ETH"}
            updated = app.state.funding_updated
            assert abs(updated - time.time()) < 5
            await until(lambda: app.state.funding_updated > updated)
            app.client.live = {}
            app.state.positions = []
            await until(lambda: app.state.prices == {} and app.state.funding_rates == {})

    asyncio.run(run())


def test_failed_funding_refresh_is_not_reported_as_fresh(make_app, monkeypatch):
    app = make_app()

    async def nothing():
        return {}  # rate-limited
    app._refresh_funding({"BTC"})
    fresh = app.state.funding_updated
    assert fresh > 0
    monkeypatch.setattr(app.client, "get_meta_and_asset_ctxs", nothing)
    app._refresh_funding({"BTC"})
    assert app.state.funding_updated == fresh
    assert app.state.funding_rates == {"BTC": 0.001}


def test_rate_limit_backoff_can_be_interrupted(make_app):
    app = make_app(ready=False)
    app.client.mainnet_429 = True

    async def run():
        async with app.run_test():
            await until(lambda: {30, 60, 120, 240, 300} <= set(app.sleeps))

    asyncio.run(run())


@pytest.mark.parametrize("action", ["close", "adopt", "ignore"])
def test_reconcile_modal(make_app, monkeypatch, tmp_path, action):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nHL_RECONCILE_ON_BOOT=1\n")
    monkeypatch.setattr(config, "ENV_FILE_PATH", env)
    monkeypatch.setattr(config, "HL_RECONCILE_ON_BOOT", True)
    app = make_app(ready=False)
    app.client.live = {"BTC": {"szi": -2.0, "entry_px": 101.0}}

    async def run():
        async with app.run_test() as pilot:
            await until(lambda: isinstance(app.screen, ReconcileModal))
            await pilot.pause()
            assert "HL_RECONCILE_ON_BOOT=1" in env.read_text()  # not answered yet
            app.screen.dismiss({"BTC": action})
            await until(lambda: "[RECONCILE] Done" in logs(app))

    asyncio.run(run())
    assert app.client.closed == (["BTC"] if action == "close" else [])
    assert app.client.stops == (["BTC"] if action == "adopt" else [])
    assert app.state.untracked_coins == ({"BTC"} if action == "ignore" else set())
    assert env.read_text() == "OTHER=1\nHL_RECONCILE_ON_BOOT=0\n"


@pytest.mark.parametrize("answer", [result(already_flat=True), result(100.0, 0.4)])
def test_unmanaged_position_that_may_be_open_keeps_its_stops(make_app, monkeypatch, answer):
    app = make_app()

    async def close_position(coin):
        return answer
    monkeypatch.setattr(app.client, "close_position", close_position)
    app._close_untracked("BTC", 1.0)
    assert app.client.cancelled == []


def test_coin_we_already_track_is_never_offered_for_adoption(make_app):
    app = make_app()
    hold(app, position("BTC"))
    app.client.live["BTC"]["szi"] = 5.0  # someone added to our position
    app._account_cycle()
    assert app.state.untracked_coins == {"BTC"}
    app._start_reconcile()
    assert "Clean start" in logs(app)


def test_pending_entry_is_not_offered_for_adoption(make_app, monkeypatch):
    monkeypatch.setattr(config, "HL_RECONCILE_ON_BOOT", True)
    app = make_app(ready=False)
    entry = PendingEntry(signal=signal("BTC"), cloid="0xab", size=0.5, is_hedge=False,
                         created_at=time.time())
    app.state.pending_entries = [entry]
    app.client.live = {"BTC": {"szi": 0.5, "entry_px": 100.0}}

    async def undecided(*args):
        raise RuntimeError("fill not visible yet")
    with monkeypatch.context() as m:
        m.setattr(app.client, "resolve_entry", undecided)
        app._account_cycle()
    assert app._reconcile_pending and app.state.pending_entries == [entry]
    assert "To adopt or close" not in logs(app)

    app.client.fills["0xab"] = result(100.0, 0.5)
    app._account_cycle()
    assert [p.coin for p in app.state.positions] == ["BTC"]
    assert "Clean start" in logs(app)


def test_failed_reconcile_changes_nothing_and_asks_again(make_app, monkeypatch):
    monkeypatch.setattr(config, "HL_RECONCILE_ON_BOOT", True)
    app = make_app(ready=False)
    app.client.live = {"BTC": {"szi": 1.0, "entry_px": 100.0}}

    async def run():
        async with app.run_test() as pilot:
            await until(lambda: isinstance(app.screen, ReconcileModal))
            await pilot.pause()
            app.client.down = True
            app.screen.dismiss({"BTC": "close"})
            await until(lambda: "will ask again" in logs(app))
            assert app.client.closed == []
            app.client.down = False
            await until(lambda: isinstance(app.screen, ReconcileModal))
            await pilot.pause()

    asyncio.run(run())


def test_restart_restores_positions_history_and_cooldown(make_app, enabled_strategies):
    app = make_app()
    app.state.daily_pnl = -12.5
    app.state.trade_history.append(record(position("ETH", entry=10.0), 11.0))
    app._handle_signal(signal("BTC", bar_ts=1000))
    app.state.positions[0].trailing_stop_price = 99.0
    app._stop_monitor_cycle()  # saves the moved stop

    again = make_app()
    assert again.state.positions == app.state.positions
    assert again.state.trade_history == app.state.trade_history
    assert again.state.daily_pnl == -12.5
    assert not again.risk.is_cooled_down("BTC")
    assert again.state.untracked_coins == set()


def test_state_is_written_only_when_something_changed(make_app, monkeypatch):
    app = make_app()
    app.state.positions = [position("BTC")]
    app._persist()
    writes = []
    monkeypatch.setattr(app_module, "save_state", writes.append)
    app._persist()
    app.state.positions[0].current_price += 1
    app._persist()
    assert writes == []
    app.state.positions[0].trailing_stop_price += 1
    app._persist()
    assert len(writes) == 1


def test_later_correction_of_a_booked_trade_is_saved(make_app):
    app = make_app()
    app.state.trade_history.append(record(position("ETH", entry=10.0), 11.0))
    app._persist()
    app.state.trade_history[0].pnl -= 0.4  # e.g. funding, read after the close
    app._persist()
    saved = AgentState()
    assert load_state(saved) and saved.trade_history[0].pnl == pytest.approx(0.6)


def test_own_account_key_warns_but_boots(make_app, monkeypatch):
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", KEY)

    def boot():
        app = make_app(ready=False)

        async def run():
            async with app.run_test():
                await until(lambda: app._last_sync)
        asyncio.run(run())
        return logs(app)

    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "")
    assert "own key" in boot()
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", KEY_ADDRESS)
    assert "own key" in boot()
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "0x" + "22" * 20)
    assert "own key" not in boot()


def test_quit_with_open_positions_saves_and_tells_the_user(make_app, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["hyperagent"])
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", KEY)

    def run(self):
        self.state.positions = [position("BTC")]

    monkeypatch.setattr(app_module.HyperAgentApp, "run", run)
    app_module.main()
    out = capsys.readouterr().out
    assert "BTC long" in out and "native" in out
    state = AgentState()
    assert load_state(state) and state.positions[0].coin == "BTC"


def test_second_instance_exits_before_the_wizard(make_app, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["hyperagent", "setup"])
    called = []
    monkeypatch.setattr(app_module, "_run_setup_flow", lambda force: called.append(force))
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", KEY)
    monkeypatch.setattr(app_module.HyperAgentApp, "run", lambda self: called.append("run"))
    first = lock_state()
    with pytest.raises(SystemExit):
        app_module.main()
    assert called == [] and "already running" in capsys.readouterr().out
    first.close()
    app_module.main()
    assert called == [True, "run"]


def test_quit_warns_about_an_unsettled_entry(make_app, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["hyperagent"])
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", KEY)

    def run(self):
        self.state.pending_entries = [PendingEntry(
            signal=signal("ETH"), cloid="0x1", size=1.0, is_hedge=False, created_at=1.0)]
    monkeypatch.setattr(app_module.HyperAgentApp, "run", run)
    app_module.main()
    assert "ETH entry order is unknown" in capsys.readouterr().out


def test_hedge_is_sized_from_primary_by_hedge_ratio(make_app):
    """Legs sized separately by volatility were a directional bet, not a spread."""
    app = make_app()
    app.state.atr = {"BTC": 0.0, "ETH": 1e9}  # would shrink a self-sized ETH leg to nothing
    sig = pair_signal()
    sig.hedge_ratio = 0.5
    assert app._execute_signal(sig) is None
    legs = {p.coin: p.size * p.entry_price for p in app.state.positions}
    assert legs["ETH"] == pytest.approx(legs["BTC"] * 0.5, rel=0.05)


def test_oversized_or_tiny_hedge_sends_no_order(make_app):
    app = make_app()
    for ratio, reason in ((50.0, "hedge_too_large"), (0.01, "size_below_min")):
        sig = pair_signal()
        sig.hedge_ratio = ratio
        assert app._execute_signal(sig) == reason
    assert app.state.positions == []


def test_kill_with_a_fast_clock_does_not_block_entries_after_it_is_corrected(make_app, enabled_strategies):
    app = make_app()
    app.state.killed_at = time.time() + 3600
    app._account_cycle()
    app._handle_signal(signal("BTC", timestamp=time.time() + 1))
    assert [p.coin for p in app.state.positions] == ["BTC"]


# ---------------------------------------------------------------------------
# Strategy enablement gate
# ---------------------------------------------------------------------------

def test_default_enables_no_strategies(monkeypatch):
    assert config.ENABLED_STRATEGIES == frozenset()
    try:
        for val in (None, "", "   , , "):
            if val is None:
                monkeypatch.delenv("HYPERAGENT_ENABLED_STRATEGIES", raising=False)
            else:
                monkeypatch.setenv("HYPERAGENT_ENABLED_STRATEGIES", val)
            importlib.reload(config)
            assert config.ENABLED_STRATEGIES == frozenset()
            assert isinstance(config.ENABLED_STRATEGIES, frozenset)
    finally:
        monkeypatch.delenv("HYPERAGENT_ENABLED_STRATEGIES", raising=False)
        importlib.reload(config)


def test_enabled_strategies_unknown_names_warn_and_are_ignored(monkeypatch, caplog):
    try:
        monkeypatch.setenv(
            "HYPERAGENT_ENABLED_STRATEGIES",
            " momentum , bogus , TREND_FOLLOWER , , funding_carry ",
        )
        with caplog.at_level(logging.WARNING, logger="hyperagent.config"):
            importlib.reload(config)
        assert config.ENABLED_STRATEGIES == frozenset({"momentum", "funding_carry"})
        warnings = " ".join(r.getMessage() for r in caplog.records)
        assert "bogus" in warnings and "TREND_FOLLOWER" in warnings
        assert "bogus" not in config.ENABLED_STRATEGIES
        assert "TREND_FOLLOWER" not in config.ENABLED_STRATEGIES

        caplog.clear()
        monkeypatch.setenv("HYPERAGENT_ENABLED_STRATEGIES", "nonexistent")
        with caplog.at_level(logging.WARNING, logger="hyperagent.config"):
            importlib.reload(config)
        assert config.ENABLED_STRATEGIES == frozenset()
        assert any("nonexistent" in r.getMessage() for r in caplog.records)
    finally:
        monkeypatch.delenv("HYPERAGENT_ENABLED_STRATEGIES", raising=False)
        importlib.reload(config)


def test_entry_gate_refuses_disabled_strategy_directly(make_app):
    assert config.ENABLED_STRATEGIES == frozenset()
    app = make_app()
    sig = signal("BTC", strategy="momentum")
    assert app._entry_blocker(sig) == "strategy_disabled"
    assert app._handle_signal(sig) == "strategy_disabled"
    assert app.client.orders == []
    assert app.state.positions == []
    assert rejections(app) == ["strategy_disabled"]


def test_strategy_worker_does_not_generate_signals_for_disabled_strategy(make_app, monkeypatch):
    assert config.ENABLED_STRATEGIES == frozenset()
    config.STRATEGY_POLL_INTERVAL = 0
    app = make_app(ready=False)
    calls = 0
    exit_checks = 0

    class CountingStrategy(StubStrategy):
        async def generate_signal(self, state):
            nonlocal calls
            calls += 1
            return await super().generate_signal(state)

    app.strategies[app.state.active_strategy] = CountingStrategy(
        signal("BTC", strategy=app.state.active_strategy)
    )
    real_exits = app._run_strategy_exits

    def track_exits():
        nonlocal exit_checks
        real_exits()
        exit_checks += 1

    monkeypatch.setattr(app, "_run_strategy_exits", track_exits)
    app.state.is_running = True

    async def run():
        async with app.run_test():
            await until(lambda: exit_checks >= 3)

    asyncio.run(run())
    assert calls == 0
    assert app.state.last_tick is None
    assert app.client.orders == []


def test_enabled_strategy_still_trades_while_others_stay_blocked(make_app, monkeypatch):
    monkeypatch.setattr(config, "ENABLED_STRATEGIES", frozenset({"momentum"}))
    app = make_app()
    assert app._handle_signal(signal("BTC", strategy="trend_follower")) == "strategy_disabled"
    assert app.client.orders == []

    assert app._handle_signal(signal("BTC", strategy="momentum")) is None
    assert [(p.coin, p.signal.strategy) for p in app.state.positions] == [("BTC", "momentum")]
    assert app.client.stops == ["BTC"]


def test_exits_stops_sync_and_kill_work_for_disabled_strategy_positions(make_app):
    assert config.ENABLED_STRATEGIES == frozenset()
    app = make_app(ready=False)
    app.client.prices.update({"AVAX": 20.0})
    app.strategies["funding_carry"] = StubStrategy(exit_reason="funding normalized")
    hold(
        app,
        position("BTC", entry=100.0, sig=signal("BTC", strategy="trend_follower")),
        position("ETH", entry=10.0, sig=signal("ETH", strategy="momentum")),
        position("SOL", entry=5.0, sig=signal("SOL", strategy="funding_carry")),
        position("AVAX", entry=20.0, sig=signal("AVAX", strategy="pairs_reversion")),
    )

    app._account_cycle()
    assert app.state.untracked_coins == set()
    assert len(app.state.positions) == 4

    # Hard stop on BTC + advance ETH high-water mark below TP (12.0) so trail rises.
    app.client.prices["BTC"] = 50.0
    app.client.prices["ETH"] = 11.5
    monitor_cycle(app)
    assert exits(app) == [("BTC", "stop_loss")]

    # Trailing stop on ETH (raised above 11.0 when price hit 11.5).
    app.client.prices["ETH"] = 11.0
    monitor_cycle(app)
    assert exits(app) == [("BTC", "stop_loss"), ("ETH", "trailing_stop")]

    # Strategy exit (should_exit) on SOL.
    app._run_strategy_exits()
    assert exits(app) == [
        ("BTC", "stop_loss"),
        ("ETH", "trailing_stop"),
        ("SOL", "funding normalized"),
    ]

    # Kill switch on AVAX.
    kill(app)
    assert exits(app) == [
        ("BTC", "stop_loss"),
        ("ETH", "trailing_stop"),
        ("SOL", "funding normalized"),
        ("AVAX", "manual"),
    ]
    assert app.state.positions == [] and app.client.live == {}


def test_app_boots_sane_with_nothing_enabled(make_app):
    from textual.widgets import Button

    assert config.ENABLED_STRATEGIES == frozenset()
    app = make_app(ready=False)

    async def run():
        async with app.run_test() as pilot:
            await until(lambda: app._last_sync)
            app._refresh_display()
            await pilot.pause()
            status = str(app.query_one("#status-bar").render())
            tick = str(app.query_one("#strategy-tick-panel").render())
            btn = app.query_one("#strategy-start-btn", Button)
            assert "DISABLED" in status and "RUNNING" not in status
            assert "disabled" in tick and "HYPERAGENT_ENABLED_STRATEGIES" in tick
            assert btn.disabled is True
            assert app.state.is_running is False

    asyncio.run(run())
    assert app.client.orders == []


def test_switching_to_disabled_strategy_while_running_stops_new_entries(make_app, monkeypatch):
    from textual.widgets import Button, Select

    monkeypatch.setattr(config, "ENABLED_STRATEGIES", frozenset({"momentum"}))
    app = make_app(ready=False)
    app.strategies["momentum"] = StubStrategy()
    app.strategies["funding_carry"] = StubStrategy(signal("ETH", strategy="funding_carry"))

    async def run():
        async with app.run_test() as pilot:
            await until(lambda: app._last_sync)
            app.state.is_running = True
            app._refresh_display()
            await pilot.pause()
            assert app.query_one("#strategy-start-btn", Button).disabled is False

            app.query_one("#strategy-select", Select).value = "funding_carry"
            await pilot.pause()
            app._refresh_display()
            await pilot.pause()

            assert app.state.active_strategy == "funding_carry"
            assert app.state.is_running is False
            assert app.state.active_suggestions == []
            assert app.query_one("#strategy-start-btn", Button).disabled is True
            status = str(app.query_one("#status-bar").render())
            tick_panel = str(app.query_one("#strategy-tick-panel").render())
            assert "DISABLED" in status and "RUNNING" not in status
            assert "disabled" in tick_panel and "no signal" not in tick_panel

    asyncio.run(run())
    assert app._handle_signal(signal("ETH", strategy="funding_carry")) == "strategy_disabled"
    assert app.client.orders == []
