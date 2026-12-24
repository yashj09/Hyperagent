"""Tests for PaperClient: order book fills, triggers, funding, liquidation,
downtime catch-up, clock changes, multi-process lock, no-/exchange safety,
FakeHL parity, and a 2,500-step property test."""

from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
import sys
import threading
import time

import pytest
from eth_account import Account
from hyperliquid.api import API
from hyperliquid.exchange import Exchange

from hyperagent import app as app_module
from hyperagent import config
from hyperagent.core import paper as paper_mod
from hyperagent.core.client import (
    ExchangeUnavailable,
    HyperLiquidClient,
    TAKER_FEE_RATE,
    order_error,
)
from hyperagent.core.paper import PaperClient
from hyperagent.core.records import generate_report
from hyperagent.core.risk import RiskManager
from hyperagent.core.state import AgentState, Signal
from hyperagent.core.store import paper_account_path

from test_client import FakeHL, MIDS, UNIVERSE, run


class FakeMainnetInfo:
    """In-memory stand-in for mainnet read-only Info with controllable L2 book,
    mark/oracle prices, candles, and funding history."""

    def __init__(self, now_fn=None):
        self.universe = [dict(a) for a in UNIVERSE]
        self.mids = dict(MIDS)
        self.marks = dict(MIDS)
        self.oracles = dict(MIDS)
        self.books = {}  # coin -> custom l2Book dict; default builds deep book around mid
        self.candles = {}  # (coin, interval) -> list[dict]
        self.funding = {}  # coin -> list[dict]
        self.coin_to_asset = {}
        self.asset_to_sz_decimals = {}
        self.name_to_coin = {}
        self._now_fn = now_fn or time.time
        self.set_perp_meta({"universe": self.universe}, 0)

    def set_perp_meta(self, meta, offset=0):
        for i, a in enumerate(meta["universe"]):
            self.coin_to_asset[a["name"]] = i + offset
            self.asset_to_sz_decimals[i + offset] = a["szDecimals"]
            self.name_to_coin[a["name"]] = a["name"]

    def meta(self):
        return {"universe": [dict(a) for a in self.universe]}

    def all_mids(self):
        return {k: str(v) for k, v in self.mids.items()}

    def meta_and_asset_ctxs(self):
        ctxs = []
        for a in self.universe:
            c = a["name"]
            px = self.marks.get(c, self.mids.get(c, 1.0))
            opx = self.oracles.get(c, px)
            ctxs.append({
                "funding": "0.0000125",
                "openInterest": "1000.0",
                "markPx": str(px),
                "oraclePx": str(opx),
                "midPx": str(self.mids.get(c, px)),
            })
        return [self.meta(), ctxs]

    def l2_snapshot(self, coin):
        if coin in self.books:
            book = dict(self.books[coin])
            book.setdefault("time", int(self._now_fn() * 1000))
            return book
        mid = self.mids[coin]
        # Default deep symmetric book at exact mid (matches FakeHL fills for parity tests).
        return {
            "coin": coin,
            "time": int(self._now_fn() * 1000),
            "levels": [
                [{"px": str(mid), "sz": "1000000", "n": 1}],
                [{"px": str(mid), "sz": "1000000", "n": 1}],
            ],
        }

    def funding_history(self, coin, start_ms, end_ms=None):
        end_ms = end_ms if end_ms is not None else int(self._now_fn() * 1000)
        return [
            e for e in self.funding.get(coin, [])
            if start_ms <= e["time"] <= end_ms
        ]

    def candles_snapshot(self, coin, interval, start_ms, end_ms):
        bars = self.candles.get((coin, interval), [])
        return [b for b in bars if int(b["T"]) >= start_ms and int(b["t"]) <= end_ms]

    def set_price(self, coin, px):
        self.mids[coin] = self.marks[coin] = self.oracles[coin] = px


class SimClock:
    def __init__(self, start=1_800_000_000.0):
        self.wall = float(start)
        self.mono = 10_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds

    def jump_wall(self, delta_seconds):
        """Simulate NTP / system clock jump without rewinding monotonic time."""
        self.wall += delta_seconds


def make_paper(tmp_path, balance=100.0, info=None, clock=None, name="paper-account.json"):
    clock = clock or SimClock()
    info = info or FakeMainnetInfo(now_fn=clock.time)
    pc = PaperClient(
        account_path=tmp_path / name,
        starting_balance=balance,
        info=info,
        clock_fn=clock.time,
        monotonic_fn=clock.monotonic,
    )
    return pc, info, clock


# ---------------------------------------------------------------------------
# Order book walking, partial fills, empty side, rejections, fees
# ---------------------------------------------------------------------------


def test_l2book_walking_vwap_partial_fill_and_empty_side(tmp_path):
    pc, info, _ = make_paper(tmp_path, balance=1000.0)
    try:
        info.set_price("SOL", 100.0)
        # Layered book: 0.4 @ 100.1, 0.5 @ 100.5, 5.0 @ 102.0 (above 1% slippage limit 101.0)
        info.books["SOL"] = {
            "coin": "SOL",
            "levels": [
                [{"px": "99.9", "sz": "10.0", "n": 1}],
                [
                    {"px": "100.1", "sz": "0.4", "n": 1},
                    {"px": "100.5", "sz": "0.5", "n": 1},
                    {"px": "102.0", "sz": "5.0", "n": 1},
                ],
            ],
        }
        # Request 2.0 SOL: only 0.9 is within 1% slippage limit (101.0) -> partial fill!
        res = run(pc.place_market_order("SOL", "buy", 2.0))
        assert res.success
        assert res.executed_size == pytest.approx(0.9)
        expected_vwap = (0.4 * 100.1 + 0.5 * 100.5) / 0.9
        assert res.executed_price == pytest.approx(expected_vwap)
        assert res.fee == pytest.approx(0.9 * expected_vwap * TAKER_FEE_RATE)
        assert res.spread == pytest.approx(0.2)

        # Book with asks completely empty -> buy rejected cleanly.
        info.books["SOL"] = {"coin": "SOL", "levels": [[{"px": "99.9", "sz": "5", "n": 1}], []]}
        fail_buy = run(pc.place_market_order("SOL", "buy", 0.5))
        assert not fail_buy.success and "could not immediately match" in fail_buy.error_message

        # Book with bids completely empty -> sell / close rejected cleanly.
        info.books["SOL"] = {"coin": "SOL", "levels": [[], [{"px": "100.1", "sz": "5", "n": 1}]]}
        fail_close = run(pc.close_position("SOL"))
        assert not fail_close.success and not fail_close.already_flat
        assert run(pc.get_open_positions())["SOL"]["szi"] == pytest.approx(0.9)
    finally:
        pc.close()


def test_order_rejections_min_notional_ticks_lots_unlisted_and_margin(tmp_path):
    pc, info, _ = make_paper(tmp_path, balance=100.0)
    try:
        info.set_price("SOL", 50.0)
        # Below $10 notional
        r = pc.submit_ioc_order("SOL", True, 0.1, 50.5)  # $5
        assert not r.success and "$10" in r.error_message

        # Invalid tick price (6 sig figs for SOL)
        r = pc.submit_ioc_order("SOL", True, 1.0, 50.123456)
        assert not r.success and "tick" in r.error_message

        # Invalid lot size (SOL has szDecimals=2)
        r = pc.submit_ioc_order("SOL", True, 1.005, 50.5)
        assert not r.success and "invalid size" in r.error_message

        # Unlisted & delisted coins
        for bad in ("XRP", "GONE"):
            r = run(pc.place_market_order(bad, "buy", 10.0))
            assert not r.success

        # Insufficient margin at 5x leverage: $100 cash -> max ~$500 notional; $600 must be rejected!
        r = run(pc.place_market_order("SOL", "buy", 12.0))  # $600 notional -> needs $120 margin
        assert not r.success and "Insufficient margin" in r.error_message
        assert run(pc.get_open_positions()) == {}

        # Within margin ($200 notional -> $40 IM at 5x): accepted!
        r = run(pc.place_market_order("SOL", "buy", 4.0))
        assert r.success and r.executed_size == pytest.approx(4.0)
    finally:
        pc.close()


def test_starting_balance_persists_when_env_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PAPER_BALANCE", 100.0)
    pc, _, _ = make_paper(tmp_path, balance=None)
    assert pc.starting_balance == 100.0
    pc.close()

    # Changing HYPERAGENT_PAPER_BALANCE later does nothing until paper-reset.
    monkeypatch.setattr(config, "PAPER_BALANCE", 999.0)
    pc2, _, _ = make_paper(tmp_path, balance=None)
    try:
        assert pc2.starting_balance == 100.0
        eq, _ = run(pc2.get_equity())
        assert eq == pytest.approx(100.0)
    finally:
        pc2.close()


# ---------------------------------------------------------------------------
# Triggers, funding, liquidation (live and downtime catch-up)
# ---------------------------------------------------------------------------


def test_triggers_fire_on_mark_price_fill_through_book_and_never_twice(tmp_path):
    pc, info, clock = make_paper(tmp_path, balance=500.0)
    try:
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 1.0)).success
        ack = run(pc.place_trigger_order("SOL", "sell", 1.0, 95.0, is_tp=False))
        assert order_error(ack) is None

        # Mid drops to 94, but mark is still 96 -> trigger must NOT fire!
        info.mids["SOL"] = 94.0
        info.marks["SOL"] = 96.0
        clock.advance(20)
        assert "SOL" in run(pc.get_open_positions())

        # Mark drops to 95.0 -> trigger fires and fills through l2Book (bid at 94.5)!
        info.marks["SOL"] = 95.0
        info.books["SOL"] = {
            "coin": "SOL",
            "levels": [[{"px": "94.5", "sz": "10.0", "n": 1}], [{"px": "95.5", "sz": "10.0", "n": 1}]],
        }
        clock.advance(20)
        assert run(pc.get_open_positions()) == {}
        assert run(pc.get_open_orders()) == []
        fills = run(pc.get_closing_fills("SOL", 0))
        assert len(fills) == 1 and fills[0]["px"] == pytest.approx(94.5)

        # Subsequent reads never fire it again.
        clock.advance(20)
        assert len(run(pc.get_closing_fills("SOL", 0))) == 1
    finally:
        pc.close()


def test_hourly_funding_applied_once_with_correct_sign(tmp_path):
    # Start at 10:30:00 UTC
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 1800)
    pc, info, _ = make_paper(tmp_path, balance=500.0, clock=clock)
    try:
        info.set_price("ETH", 1000.0)
        assert run(pc.place_market_order("ETH", "buy", 0.2)).success  # $200 long
        cash_after_open = pc._cash

        # Cross into next hour (11:00:05) with positive funding rate 0.001 (long pays).
        hour_ms = int((base_hour + 3600) * 1000)
        info.funding["ETH"] = [{"coin": "ETH", "fundingRate": "0.001", "time": hour_ms + 50}]
        clock.advance(1805)
        run(pc.get_open_positions())

        expected_payment = -0.2 * 1000.0 * 0.001  # -$0.20
        assert pc._cash == pytest.approx(cash_after_open + expected_payment)
        assert run(pc.get_funding("ETH", 0, hour_ms + 1000)) == pytest.approx(expected_payment)

        # Repeated polls + restart never apply that hour twice.
        clock.advance(30)
        run(pc.get_open_positions())
        assert pc._cash == pytest.approx(cash_after_open + expected_payment)
    finally:
        pc.close()

    pc2, _, _ = make_paper(tmp_path, balance=500.0, info=info, clock=clock)
    try:
        run(pc2.get_open_positions())
        assert pc2._cash == pytest.approx(cash_after_open + expected_payment)
    finally:
        pc2.close()


def test_downtime_trigger_funding_and_liquidation_in_same_gap(tmp_path):
    """A trigger, hourly funding, and liquidation all fall into the same downtime
    and must execute in chronological order."""
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 300)  # 00:05
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("BTC", 1000.0)
    info.set_price("SOL", 100.0)

    pc, _, _ = make_paper(tmp_path, balance=100.0, info=info, clock=clock)
    # Open BTC long 0.1 ($100 notional, SL at $950) and SOL long 3.5 ($350 notional, no SL).
    # Total notional $450 at 5x -> IM $90 <= $100 cash.
    assert run(pc.place_market_order("BTC", "buy", 0.1)).success
    assert order_error(run(pc.place_trigger_order("BTC", "sell", 0.1, 950.0, is_tp=False))) is None
    assert run(pc.place_market_order("SOL", "buy", 3.5)).success
    pc.close()

    # Bot is offline for 2 hours: 00:05 -> 02:05.
    # Minute 00:15: BTC drops to 940 -> BTC SL trigger fires at 950 (loss -$5 + fee).
    # Hour  01:00: SOL pays funding (rate 0.01 -> -$3.50).
    # Minute 01:30: SOL crashes to 75 -> equity drops below maintenance margin -> SOL liquidated!
    t15 = int((base_hour + 900) * 1000)
    t_fund = int((base_hour + 3600) * 1000)
    t90 = int((base_hour + 5400) * 1000)

    info.candles[("BTC", "1m")] = [
        {"t": t15, "T": t15 + 59_999, "o": "1000", "h": "1005", "l": "940", "c": "945"},
    ]
    info.candles[("SOL", "1m")] = [
        {"t": t15, "T": t15 + 59_999, "o": "100", "h": "101", "l": "99", "c": "100"},
        {"t": t90, "T": t90 + 59_999, "o": "95", "h": "96", "l": "70", "c": "72"},
    ]
    info.funding["SOL"] = [{"coin": "SOL", "fundingRate": "0.01", "time": t_fund + 10}]
    info.funding["BTC"] = [{"coin": "BTC", "fundingRate": "0.01", "time": t_fund + 10}]

    clock.advance(7200)  # 02:05
    info.set_price("BTC", 945.0)
    info.set_price("SOL", 72.0)

    pc2, _, _ = make_paper(tmp_path, balance=100.0, info=info, clock=clock)
    try:
        positions = run(pc2.get_open_positions())
        assert positions == {}
        btc_fills = run(pc2.get_closing_fills("BTC", 0))
        sol_fills = run(pc2.get_closing_fills("SOL", 0))
        assert len(btc_fills) == 1 and btc_fills[0]["reason"] == "trigger_sl"
        assert btc_fills[0]["time"] == t15
        assert len(sol_fills) == 1 and "liquidation" in sol_fills[0]["reason"]
        assert sol_fills[0]["time"] == t90
        # BTC was already closed at 00:15 so it did NOT pay 01:00 funding; SOL DID!
        assert run(pc2.get_funding("BTC", 0, t90 + 1000)) == 0.0
        assert run(pc2.get_funding("SOL", 0, t90 + 1000)) == pytest.approx(-3.5)
        assert btc_fills[0]["time"] < t_fund < sol_fills[0]["time"]
        assert pc2._cash >= 0.0
    finally:
        pc2.close()


def test_downtime_candle_touching_both_stop_and_target_assumes_stop_and_coarse_fallback(tmp_path):
    clock = SimClock(start=1_800_000_000.0)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)

    pc, _, _ = make_paper(tmp_path, balance=500.0, info=info, clock=clock)
    assert run(pc.place_market_order("SOL", "buy", 1.0)).success
    assert order_error(run(pc.place_trigger_order("SOL", "sell", 1.0, 95.0, is_tp=False))) is None
    assert order_error(run(pc.place_trigger_order("SOL", "sell", 1.0, 108.0, is_tp=True))) is None
    pc.close()

    # 1m candles unavailable -> falls back to 5m candle that touches BOTH 95 (SL) and 108 (TP).
    t0 = int(clock.time() * 1000) + 60_000
    info.candles[("SOL", "1m")] = []
    info.candles[("SOL", "5m")] = [
        {"t": t0, "T": t0 + 299_999, "o": "100", "h": "112", "l": "92", "c": "105"},
    ]
    clock.advance(600)

    pc2, _, _ = make_paper(tmp_path, balance=500.0, info=info, clock=clock)
    try:
        notes = run(pc2.catch_up())
        assert any("5m candles" in n for n in notes)
        fills = run(pc2.get_closing_fills("SOL", 0))
        assert len(fills) == 1
        assert fills[0]["reason"] == "trigger_sl"
        assert fills[0]["px"] == pytest.approx(95.0)
    finally:
        pc2.close()


# ---------------------------------------------------------------------------
# Clock change and two processes on one paper account
# ---------------------------------------------------------------------------


def test_clock_jump_backward_and_forward(tmp_path):
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 3610)  # 01:00:10
    info = FakeMainnetInfo(now_fn=lambda: base_hour + 3610)
    info.set_price("SOL", 100.0)
    pc, _, _ = make_paper(tmp_path, balance=500.0, info=info, clock=clock)
    try:
        assert run(pc.place_market_order("SOL", "buy", 1.0)).success
        last_active = pc._last_active_ms

        # Wall clock jumps BACKWARD by 2 hours: last_active_ms must not rewind, no crash.
        clock.jump_wall(-7200)
        clock.mono += 20
        assert "SOL" in run(pc.get_open_positions())
        assert pc._last_active_ms == last_active

        # Wall clock jumps FORWARD by 60s ahead of server book timestamp -> clock_offset detects it!
        clock.jump_wall(7260)  # now 60s ahead of info._now_fn
        pc._fetch_l2_book("SOL")
        assert pc.clock_offset == pytest.approx(60.0, abs=1.0)
    finally:
        pc.close()


def test_two_processes_cannot_share_one_paper_account(tmp_path):
    acct = tmp_path / "paper-account.json"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from hyperagent.core.paper import PaperClient\n"
        "class I:\n"
        "  def meta(self): return {'universe': []}\n"
        "pc = PaperClient(account_path=Path(sys.argv[1]), starting_balance=100.0, info=I())\n"
        "print('LOCKED', flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(acct)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        assert child.stdout.readline().strip() == "LOCKED"
        with pytest.raises(RuntimeError, match="locked by another process"):
            PaperClient(account_path=acct, starting_balance=100.0, info=FakeMainnetInfo())
    finally:
        child.kill()
        child.communicate()

    # Once first process dies, the lock is released and a new process opens cleanly.
    pc = PaperClient(account_path=acct, starting_balance=100.0, info=FakeMainnetInfo())
    pc.close()


# ---------------------------------------------------------------------------
# Proof: paper mode NEVER creates Exchange, NEVER signs, NEVER calls /exchange
# ---------------------------------------------------------------------------


def test_paper_mode_never_signs_or_calls_exchange_even_with_key_set(
    tmp_path, monkeypatch, enabled_strategies
):
    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(tmp_path / "state-paper.json"))
    monkeypatch.setattr(config, "MODE", "paper")
    monkeypatch.setattr(config, "PAPER_BALANCE", 200.0)
    # Present a real-looking private key to prove paper mode completely ignores it.
    monkeypatch.setattr(config, "HL_AGENT_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(config, "HL_MAIN_ADDRESS", "0x" + "22" * 20)

    def forbid(*args, **kwargs):
        raise AssertionError("paper mode must never sign, load keys, or construct Exchange")

    monkeypatch.setattr(Exchange, "__init__", forbid)
    monkeypatch.setattr(Account, "from_key", staticmethod(forbid))
    monkeypatch.setattr(Account, "sign_message", staticmethod(forbid))

    info = FakeMainnetInfo()
    info.set_price("BTC", 50000.0)
    info.set_price("SOL", 100.0)
    monkeypatch.setattr(
        PaperClient,
        "_init_info_with_retries",
        staticmethod(lambda url, session, max_retries=3: info),
    )

    def guard_post(self, path, payload=None):
        assert path != "/exchange", "paper mode called /exchange"
        assert "testnet" not in self.base_url, "paper mode touched testnet"
        raise AssertionError(f"unexpected raw API.post: {path}")

    monkeypatch.setattr(API, "post", guard_post)
    monkeypatch.setattr(app_module.RegimeDetector, "update", lambda self, s: asyncio.sleep(0))

    app = app_module.HyperAgentApp()
    try:
        assert isinstance(app.client, PaperClient)
        assert app.client.exchange is None
        app.state.is_running = True
        app._account_cycle()
        assert app.state.account_value == pytest.approx(200.0)

        sig = Signal("SOL", "LONG", "momentum", 75, "HIGH", "test", timestamp=time.time())
        assert app._handle_signal(sig) is None
        assert [p.coin for p in app.state.positions] == ["SOL"]

        info.set_price("SOL", 105.0)
        app.client._mids_cache = (0.0, {})
        app.client._meta_cache = (0.0, None)
        run(app.risk.force_close(["SOL"]))
        app._account_cycle()
        assert app.state.positions == []

        # Report agrees to the cent!
        rep = generate_report(state_file=tmp_path / "state-paper.json", mode="paper")
        assert rep.agrees_to_cent is True
    finally:
        app.client.close()


# ---------------------------------------------------------------------------
# Parity: same scripted scenario on PaperClient vs FakeHL
# ---------------------------------------------------------------------------


def test_same_scripted_scenario_matches_between_paper_and_fake_hl(tmp_path, monkeypatch):
    def run_scenario(kind):
        state = AgentState(account_value=1000.0)
        if kind == "fake_hl":
            hl = FakeHL()
            monkeypatch.setattr(
                API, "post", lambda self, path, payload=None: hl.post(self, path, payload)
            )
            client = HyperLiquidClient(private_key="0x" + "11" * 32)
            set_px = lambda c, px: hl.mids.__setitem__(c, px)
        else:
            clock = SimClock()
            info = FakeMainnetInfo(now_fn=clock.time)
            client = PaperClient(
                account_path=tmp_path / "parity-paper.json",
                starting_balance=1000.0,
                info=info,
                clock_fn=clock.time,
                monotonic_fn=clock.monotonic,
            )
            def set_px(c, px):
                info.set_price(c, px)
                client._mids_cache = (0.0, {})
                client._meta_cache = (0.0, None)

        try:
            risk = RiskManager(client, state)
            # 1. Open SOL long via market order + native stops
            res1 = run(client.place_market_order("SOL", "buy", 2.0))
            assert res1.success
            sig1 = Signal("SOL", "LONG", "momentum", 75, "HIGH", "parity")
            from hyperagent.core.state import ActivePosition
            p1 = ActivePosition(
                "SOL", "long", res1.executed_price, res1.executed_price, res1.executed_size,
                res1.executed_price * 0.98, res1.executed_price * 1.035,
                res1.executed_price * 0.985, res1.executed_price, sig1, time.time(),
            )
            state.positions.append(p1)
            assert run(risk.on_position_opened(p1)) is True

            # 2. Price rallies +2%, trailing stop moves up, then drops to trigger trailing stop
            set_px("SOL", MIDS["SOL"] * 1.02)
            risk.update_position_prices(run(client.get_exchange_prices()))
            run(risk.check_trailing_stops())
            assert len(state.positions) == 1

            set_px("SOL", MIDS["SOL"] * 1.002)
            risk.update_position_prices(run(client.get_exchange_prices()))
            run(risk.check_trailing_stops())
            assert state.positions == []

            # 3. Open ETH short + force close via kill switch
            res2 = run(client.place_market_order("ETH", "sell", 0.1))
            assert res2.success
            sig2 = Signal("ETH", "SHORT", "momentum", 75, "HIGH", "parity")
            p2 = ActivePosition(
                "ETH", "short", res2.executed_price, res2.executed_price, res2.executed_size,
                res2.executed_price * 1.02, res2.executed_price * 0.965,
                res2.executed_price * 1.015, res2.executed_price, sig2, time.time(),
            )
            state.positions.append(p2)
            assert run(risk.on_position_opened(p2)) is True
            set_px("ETH", MIDS["ETH"] * 0.99)
            run(risk.force_close(["ETH"]))
            run(risk.sync_with_exchange())

            return [
                (
                    t.coin, t.side, round(t.size, 6), round(t.entry_price, 6),
                    round(t.exit_price, 6), round(t.fees, 6), round(t.pnl, 6), t.exit_reason,
                )
                for t in state.trade_history
            ]
        finally:
            if hasattr(client, "close"):
                client.close()

    hl_trades = run_scenario("fake_hl")
    paper_trades = run_scenario("paper")
    assert len(hl_trades) == 2
    assert paper_trades == hl_trades


# ---------------------------------------------------------------------------
# Property-style test: 2,500 random steps with fixed seed
# ---------------------------------------------------------------------------


def test_paper_exchange_property_conservation_margin_triggers_restarts(tmp_path, monkeypatch):
    """Run 2,500 seeded random orders, price moves, hourly funding, triggers,
    liquidations, and restarts; verify invariants after every single step."""
    # Disable per-step fsync inside the 2,500-step stress loop (atomic_write
    # itself is tested separately in test_store.py) so this finishes in ~1-2s.
    monkeypatch.setattr(os, "fsync", lambda _fd: None)

    rng = random.Random(20261225)
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 600)
    info = FakeMainnetInfo(now_fn=clock.time)
    coins = ["BTC", "ETH", "SOL", "DOGE"]
    for c, px in (("BTC", 50000.0), ("ETH", 2500.0), ("SOL", 100.0), ("DOGE", 0.15)):
        info.set_price(c, px)

    acct_path = tmp_path / "prop-paper.json"
    pc = PaperClient(
        account_path=acct_path,
        starting_balance=1000.0,
        info=info,
        clock_fn=clock.time,
        monotonic_fn=clock.monotonic,
    )
    fired_trigger_oids: set[int] = set()
    seen_tids: set[int] = set()
    funding_hours_added: set[tuple[str, int]] = set()
    delayed_funding: list[tuple[int, str, dict]] = []  # (publish_at_step, coin, event)
    steps = 2500

    def publish_hours_up_to(now_sec: float, delay_steps: int = 0) -> None:
        cur_h = (int(now_sec) // 3600) * 3600 * 1000
        start_h = (int(base_hour) // 3600) * 3600 * 1000
        h = cur_h
        # Only backfill hours since last added to stay O(1) per step.
        while h >= start_h and (coins[0], h) not in funding_hours_added:
            for c in coins:
                funding_hours_added.add((c, h))
                rate = rng.uniform(-0.0005, 0.0005)
                ev = {"coin": c, "fundingRate": f"{rate:.8f}", "time": h + 5}
                if delay_steps == 0:
                    info.funding.setdefault(c, []).append(ev)
                else:
                    delayed_funding.append((step + delay_steps, c, ev))
            h -= 3_600_000

    try:
        for step in range(steps):
            # Publish any delayed funding rates whose publication step arrived.
            if delayed_funding:
                still_waiting = []
                for pub_step, c, ev in delayed_funding:
                    if step >= pub_step:
                        info.funding.setdefault(c, []).append(ev)
                    else:
                        still_waiting.append((pub_step, c, ev))
                delayed_funding = still_waiting

            action = rng.choices(
                ["price_move", "order", "trigger", "funding_step", "close", "restart"],
                weights=[32, 24, 14, 12, 12, 6],
                k=1,
            )[0]

            if action == "price_move":
                coin = rng.choice(coins)
                # Mostly small moves, occasional sharp 12% crash/spike to trigger stops & liqs.
                mult = rng.choice([0.88, 1.12]) if rng.random() < 0.04 else rng.uniform(0.97, 1.03)
                new_px = max(0.01, info.mids[coin] * mult)
                info.set_price(coin, new_px)
                # Vary book depth (thin, layered, or deep)
                if rng.random() < 0.25:
                    info.books[coin] = {
                        "coin": coin,
                        "levels": [
                            [{"px": str(new_px * 0.999), "sz": "10", "n": 1},
                             {"px": str(new_px * 0.995), "sz": "500", "n": 1}],
                            [{"px": str(new_px * 1.001), "sz": "10", "n": 1},
                             {"px": str(new_px * 1.005), "sz": "500", "n": 1}],
                        ],
                    }
                else:
                    info.books.pop(coin, None)
                clock.advance(20)
                publish_hours_up_to(clock.time(), delay_steps=rng.choice([0, 0, 2]))
                pc._mids_cache = (0.0, {})
                pc._meta_cache = (0.0, None)
                run(pc.get_open_positions())

            elif action == "order":
                coin = rng.choice(coins)
                side = rng.choice(["buy", "sell"])
                usd = rng.uniform(5.0, 1500.0)
                sz = pc.format_size(usd / info.mids[coin], coin)
                before_positions = dict(pc._positions)
                res = run(pc.place_market_order(coin, side, sz))
                if res.success:
                    # After any opening/increasing fill, free margin must never be negative.
                    eq, avail = run(pc.get_equity())
                    im = pc._compute_initial_margin_unlocked(pc._last_mark_prices)
                    old_abs = abs(before_positions.get(coin, {}).get("szi", 0.0))
                    new_abs = abs(pc._positions.get(coin, {}).get("szi", 0.0))
                    if new_abs > old_abs + 1e-9:
                        assert eq - im >= -1e-6, (step, eq, im, avail)

            elif action == "trigger":
                if pc._positions:
                    coin = rng.choice(list(pc._positions.keys()))
                    pos = pc._positions[coin]
                    is_long = pos["szi"] > 0
                    is_tp = rng.choice([True, False])
                    offset = (0.03 if is_tp else -0.03) * (1 if is_long else -1)
                    trig_px = info.marks[coin] * (1 + offset)
                    run(pc.place_trigger_order(
                        coin, "sell" if is_long else "buy", abs(pos["szi"]), trig_px, is_tp=is_tp
                    ))

            elif action == "funding_step":
                # Cross the hour; sometimes delay rate publication, fail once, or
                # close a position right after the hour before the rate arrives.
                clock.advance(3600)
                delay = rng.choice([0, 0, 2, 5])
                publish_hours_up_to(clock.time(), delay_steps=delay)
                pc._meta_cache = (0.0, None)
                if rng.random() < 0.25:
                    # Inject a transient funding_history failure at the hour.
                    real_fh = info.funding_history
                    info.funding_history = lambda *a: (_ for _ in ()).throw(ConnectionError("blip"))
                    try:
                        run(pc.get_open_positions())
                    except ExchangeUnavailable:
                        pass  # expected if catch-up was pending after a restart
                    finally:
                        info.funding_history = real_fh
                    if not pc._caught_up:
                        clock.advance(20)
                        publish_hours_up_to(clock.time(), delay_steps=0)
                        run(pc.get_open_positions())
                else:
                    run(pc.get_open_positions())
                # Occasionally close right after the hour while funding is still pending.
                if delay > 0 and pc._positions and rng.random() < 0.5:
                    run(pc.close_position(rng.choice(list(pc._positions.keys()))))

            elif action == "close":
                if pc._positions:
                    coin = rng.choice(list(pc._positions.keys()))
                    run(pc.close_position(coin))

            elif action == "restart":
                snap_cash = pc._cash
                snap_pos = json.dumps(pc._positions, sort_keys=True)
                snap_orders = json.dumps(pc._open_orders, sort_keys=True)
                snap_pending = json.dumps(pc._pending_funding, sort_keys=True)
                snap_fills = len(pc._fills)
                snap_funding = len(pc._funding_payments)
                pc.close()
                pc = PaperClient(
                    account_path=acct_path,
                    starting_balance=9999.0,  # must be ignored on reload
                    info=info,
                    clock_fn=clock.time,
                    monotonic_fn=clock.monotonic,
                )
                assert pc._cash == pytest.approx(snap_cash)
                assert json.dumps(pc._positions, sort_keys=True) == snap_pos
                assert json.dumps(pc._open_orders, sort_keys=True) == snap_orders
                assert json.dumps(pc._pending_funding, sort_keys=True) == snap_pending
                assert len(pc._fills) == snap_fills
                assert len(pc._funding_payments) == snap_funding

            # --- Invariants checked after EVERY step ---
            # 1. Money conservation to well below the cent (1e-6).
            closed_pnl = sum(float(f["closedPnl"]) for f in pc._fills)
            fees = sum(float(f["fee"]) for f in pc._fills)
            liq_pen = sum(float(f.get("liquidation_penalty", "0.0")) for f in pc._fills)
            funding = sum(float(p["usdc"]) for p in pc._funding_payments)
            expected_cash = pc.starting_balance + closed_pnl - fees + funding - liq_pen
            assert abs(pc._cash - expected_cash) < 1e-6, (step, pc._cash, expected_cash)

            # 2. No order fires twice and every tid is unique.
            for f in pc._fills[len(seen_tids):]:
                tid = int(f["tid"])
                assert tid not in seen_tids
                seen_tids.add(tid)
                if str(f.get("reason", "")).startswith("trigger_"):
                    oid = int(f["oid"])
                    assert oid not in fired_trigger_oids, f"trigger oid {oid} fired twice"
                    fired_trigger_oids.add(oid)

        # Drain any remaining delayed funding and verify all pending hours settle cleanly.
        for _pub_step, c, ev in delayed_funding:
            info.funding.setdefault(c, []).append(ev)
        clock.advance(20)
        run(pc.get_equity())
        assert pc._pending_funding == {}
        closed_pnl = sum(float(f["closedPnl"]) for f in pc._fills)
        fees = sum(float(f["fee"]) for f in pc._fills)
        liq_pen = sum(float(f.get("liquidation_penalty", "0.0")) for f in pc._fills)
        funding = sum(float(p["usdc"]) for p in pc._funding_payments)
        assert abs(pc._cash - (pc.starting_balance + closed_pnl - fees + funding - liq_pen)) < 1e-6
    finally:
        pc.close()


# ---------------------------------------------------------------------------
# Review finding tests (A1-A4 & Section B mutation coverage)
# ---------------------------------------------------------------------------


def test_late_funding_blip_restart_close_and_reopen_all_agree(
    tmp_path, monkeypatch, enabled_strategies
):
    """Covers A1 & A2: late funding publication, network blip at the hour,
    close 1s after hour before rate arrives, restart, and reopen before
    settlement — booked trade PnL, paper account, and report all agree."""
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 3590)  # 00:59:50 (normal live running across hour)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)

    sf = tmp_path / "state-paper.json"
    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(sf))
    monkeypatch.setattr(config, "MODE", "paper")
    monkeypatch.setattr(config, "PAPER_BALANCE", 1000.0)
    monkeypatch.setattr(config, "POSITION_SIZE_USD", 500)
    monkeypatch.setattr(config, "MAX_POSITION_SIZE_USD", 1000)
    monkeypatch.setattr(app_module.RegimeDetector, "update", lambda self, s: asyncio.sleep(0))

    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)
    monkeypatch.setattr(
        PaperClient,
        "_init_info_with_retries",
        staticmethod(lambda url, session, max_retries=3: info),
    )

    app = app_module.HyperAgentApp()
    try:
        app.state.is_running = True
        app._account_cycle()
        # Open 5 SOL long ($500 notional) at 00:50:00.
        sig1 = Signal("SOL", "LONG", "momentum", 75, "HIGH", "t1", timestamp=clock.time())
        assert app._handle_signal(sig1) is None
        assert app.state.positions[0].size == pytest.approx(5.0)

        # Cross 01:00:00 -> 01:00:01 (11s later, normal live running); rate not published yet, AND funding_history blips!
        clock.advance(11)
        real_fh = info.funding_history
        info.funding_history = lambda *a: (_ for _ in ()).throw(ConnectionError("blip"))
        # Close 1s after the hour before rate arrives.
        run(app.risk.force_close(["SOL"]))
        app._account_cycle()
        info.funding_history = real_fh

        assert len(app.state.trade_history) == 1
        assert "funding" in app.state.trade_history[0].unsettled
        assert len(app.client._pending_funding) == 1
        app._persist()
    finally:
        app.client.close()

    # Restart while funding is still unsettled AND reopen SOL in opposite direction!
    clock.advance(5)
    app2 = app_module.HyperAgentApp()
    try:
        app2.state.is_running = True
        app2.state.last_trade_time.clear()  # bypass cooldown to test immediate reopen
        app2._account_cycle()
        assert len(app2.client._pending_funding) == 1

        # Reopen SOL SHORT (different size: -2 SOL) BEFORE 01:00 funding arrives!
        sig2 = Signal(
            "SOL", "SHORT", "momentum", 75, "HIGH", "t2",
            position_size_usd=200.0, timestamp=clock.time(),
        )
        assert app2._handle_signal(sig2) is None
        assert app2.state.positions[0].side == "short"

        # Now the 01:00 rate (0.001) finally arrives!
        hour_ms = int((base_hour + 3600) * 1000)
        info.funding["SOL"] = [{"coin": "SOL", "fundingRate": "0.001", "time": hour_ms + 7}]
        clock.advance(30)
        app2._account_cycle()

        # Must settle using the SAVED +5.0 SOL long (-$0.50), NOT the reopened -2.0 short!
        assert app2.client._pending_funding == {}
        assert len(app2.client._funding_payments) == 1
        assert app2.client._funding_payments[0]["usdc"] == pytest.approx(-0.50)

        # Booked trade 1 PnL must include the late -$0.50 funding!
        t1 = app2.state.trade_history[0]
        assert "funding" not in t1.unsettled
        expected_t1_pnl = -(500.0 * TAKER_FEE_RATE * 2) - 0.50
        assert t1.pnl == pytest.approx(expected_t1_pnl)

        # Close reopened trade 2 and confirm 01:00 funding is NOT double-counted onto trade 2.
        clock.advance(30)
        run(app2.risk.force_close(["SOL"]))
        app2._account_cycle()
        t2 = app2.state.trade_history[1]
        assert "funding" not in t2.unsettled
        assert t2.pnl == pytest.approx(-(200.0 * TAKER_FEE_RATE * 2))

        # Account cash, sum of booked trade PnLs, and `hyperagent report` all agree to the cent!
        assert app2.client._cash == pytest.approx(1000.0 + t1.pnl + t2.pnl)
        rep = generate_report(state_file=sf, mode="paper")
        assert rep.agrees_to_cent is True
    finally:
        app2.client.close()


def test_downtime_catch_up_fails_closed_retries_and_skips_dead_coin(tmp_path):
    """Covers A3: transient candle/funding fetch failure keeps gap open, raises
    ExchangeUnavailable, backs off, and closes stopped position once recovered;
    delisted/empty-history coin logs and does not block forever."""
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 60)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)

    pc, _, _ = make_paper(tmp_path, balance=1000.0, info=info, clock=clock)
    assert run(pc.place_market_order("SOL", "buy", 5.0)).success
    assert order_error(run(pc.place_trigger_order("SOL", "sell", 5.0, 95.0, is_tp=False))) is None
    pc.close()

    start_ms = int(clock.time() * 1000)
    clock.advance(1800)  # 30 min downtime
    t0 = (start_ms // 60_000) * 60_000
    info.candles[("SOL", "1m")] = [
        {"t": t0 + k * 60_000, "T": t0 + k * 60_000 + 59_999,
         "o": "100", "h": "100", "l": "90" if k == 10 else "99", "c": "99"}
        for k in range(31)
    ]

    calls = [0]
    real_cs = info.candles_snapshot

    def flaky_candles(*args):
        calls[0] += 1
        raise ConnectionError("blip")

    info.candles_snapshot = flaky_candles
    pc2 = PaperClient(
        account_path=tmp_path / "paper-account.json",
        info=info, clock_fn=clock.time, monotonic_fn=clock.monotonic,
    )
    try:
        with pytest.raises(ExchangeUnavailable):
            run(pc2.get_equity())
        assert calls[0] == 1  # failed closed immediately without hammering all intervals
        assert not pc2._caught_up

        # Immediately retrying respects backoff (0 new requests).
        with pytest.raises(ExchangeUnavailable):
            run(pc2.get_equity())
        assert calls[0] == 1

        # Network recovers and backoff expires -> gap is replayed and stop fires!
        info.candles_snapshot = real_cs
        clock.advance(30)
        run(pc2.get_equity())
        assert pc2._caught_up is True
        assert run(pc2.get_open_positions()) == {}
    finally:
        pc2.close()

    # Permanently empty-history coin (exchange answers [] cleanly) logs & does not block forever.
    clock2 = SimClock(start=base_hour + 60)
    info2 = FakeMainnetInfo(now_fn=clock2.time)
    info2.set_price("SOL", 100.0)
    pc3, _, _ = make_paper(tmp_path, balance=1000.0, info=info2, clock=clock2, name="dead.json")
    assert run(pc3.place_market_order("SOL", "buy", 1.0)).success
    pc3.close()

    clock2.advance(600)
    pc4 = PaperClient(
        account_path=tmp_path / "dead.json",
        info=info2, clock_fn=clock2.time, monotonic_fn=clock2.monotonic,
    )
    try:
        notes = run(pc4.catch_up())
        assert pc4._caught_up is True
        assert any("no candles across all intervals" in n for n in notes)
    finally:
        pc4.close()


def test_last_active_ms_persists_every_minute_so_crash_restart_replays_nothing(tmp_path):
    """Covers A4: holding a position for 2 hours without fills persists
    _last_active_ms every minute so even an ungraceful restart does not replay
    already-lived-through hours."""
    clock = SimClock(start=1_800_000_060.0)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)
    acct = tmp_path / "active.json"
    pc = PaperClient(
        account_path=acct, starting_balance=1000.0, info=info,
        clock_fn=clock.time, monotonic_fn=clock.monotonic,
    )
    try:
        assert run(pc.place_market_order("SOL", "buy", 5.0)).success
        assert order_error(run(pc.place_trigger_order("SOL", "sell", 5.0, 95.0, is_tp=False))) is None
        s = int(clock.time() * 1000)
        bars = []
        for k in range(120):
            px = 100.0 + k * 0.25
            clock.advance(60)
            info.set_price("SOL", px)
            run(pc.get_equity())
            t = (s // 60_000) * 60_000 + (k + 1) * 60_000
            # Include a wick down to 90 in minute 10 that live mark never touched.
            low = 90.0 if k == 10 else px
            bars.append({"t": t, "T": t + 59_999, "o": str(px), "h": str(px), "l": str(low), "c": str(px)})

        # Check on disk BEFORE pc.close() (simulating SIGKILL!).
        saved = json.loads(acct.read_text())
        assert saved["last_active_ms"] == int(clock.time() * 1000)
    finally:
        pc.close()

    # Restart 30s later: old wick at minute 10 must NOT be replayed!
    clock.advance(30)
    info.candles[("SOL", "1m")] = bars
    pc2 = PaperClient(
        account_path=acct, info=info, clock_fn=clock.time, monotonic_fn=clock.monotonic,
    )
    try:
        assert "SOL" in run(pc2.get_open_positions())
    finally:
        pc2.close()


def test_trigger_and_reduce_only_are_clipped_to_position(tmp_path):
    """Catches 'trigger may exceed position' and 'reduce-only not clipped'."""
    pc, info, clock = make_paper(tmp_path, balance=1000.0)
    try:
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 2.0)).success
        # Place trigger for full 2.0, then reduce position to 1.0 first.
        assert order_error(run(pc.place_trigger_order("SOL", "sell", 2.0, 95.0, is_tp=False))) is None
        r = pc.submit_ioc_order("SOL", False, 1.0, 99.0, reduce_only=True)
        assert r.success and r.executed_size == pytest.approx(1.0)
        assert run(pc.get_open_positions())["SOL"]["szi"] == pytest.approx(1.0)

        # Trigger fires at 95 -> must close only the remaining 1.0, NOT flip to -1.0 short!
        info.set_price("SOL", 94.0)
        clock.advance(20)
        pc._meta_cache = (0.0, None)
        assert run(pc.get_open_positions()) == {}

        # Also test direct reduce-only order larger than position -> clipped to held size.
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 1.0)).success
        r2 = pc.submit_ioc_order("SOL", False, 3.0, 99.0, reduce_only=True)
        assert r2.success and r2.executed_size == pytest.approx(1.0)
        assert run(pc.get_open_positions()) == {}
    finally:
        pc.close()


def test_funding_never_charged_for_hour_before_position_opened(tmp_path):
    """Catches 'funding charged before opening'."""
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 30)  # 00:00:30 (30s AFTER the hour!)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)
    hour_ms = int(base_hour * 1000)
    info.funding["SOL"] = [{"coin": "SOL", "fundingRate": "0.01", "time": hour_ms + 7}]

    pc, _, _ = make_paper(tmp_path, balance=500.0, info=info, clock=clock)
    try:
        assert run(pc.place_market_order("SOL", "buy", 2.0)).success
        cash_after_open = pc._cash
        clock.advance(30)
        run(pc.get_equity())
        assert pc._funding_payments == []
        assert pc._pending_funding == {}
        assert pc._cash == pytest.approx(cash_after_open)
    finally:
        pc.close()


def test_exact_liquidation_price_threshold(tmp_path):
    """Hand-worked exact maintenance margin boundary (catches halved liquidation threshold).

    SOL maxLeverage = 10 -> MM rate = 1 / (2 * 10) = 5%.
    cash_init = 100.0, open 3.0 SOL long @ 100.0 -> fee = 0.135 -> cash = 99.865.
    equity(P) = 99.865 + 3*(P - 100) = 3P - 200.135.
    MM(P) = 3 * P / 20 = 0.15P.
    Exact liquidation price: 2.85P = 200.135 => P_liq = 70.222807...
    (If MM were halved to 2.5%, P_liq would drop to 68.4222...)
    """
    pc, info, clock = make_paper(tmp_path, balance=100.0)
    try:
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 3.0)).success

        # Just above exact P_liq (70.25): equity 10.615 > MM 10.5375 -> survives!
        info.set_price("SOL", 70.25)
        clock.advance(20)
        pc._meta_cache = (0.0, None)
        assert "SOL" in run(pc.get_open_positions())

        # Just below exact P_liq (70.20): equity 10.465 < MM 10.530 -> liquidated!
        info.set_price("SOL", 70.20)
        clock.advance(20)
        pc._meta_cache = (0.0, None)
        assert run(pc.get_open_positions()) == {}
        fills = run(pc.get_closing_fills("SOL", 0))
        assert len(fills) == 1 and "liquidation" in fills[0]["reason"]
    finally:
        pc.close()


def test_downtime_gap_stop_fills_at_candle_open_not_trigger(tmp_path):
    """Catches 'gap stop fills at trigger': a candle that gaps past the stop fills at open."""
    for side, entry, sl, o, h, l, c in (
        ("buy", 100.0, 95.0, 91.0, 92.0, 90.0, 91.0),
        ("sell", 100.0, 105.0, 109.0, 110.0, 108.0, 109.0),
    ):
        clock = SimClock(start=1_800_000_000.0)
        info = FakeMainnetInfo(now_fn=clock.time)
        info.set_price("SOL", entry)
        acct = tmp_path / f"gap-{side}.json"
        pc = PaperClient(
            account_path=acct, starting_balance=500.0, info=info,
            clock_fn=clock.time, monotonic_fn=clock.monotonic,
        )
        assert run(pc.place_market_order("SOL", side, 1.0)).success
        close_side = "sell" if side == "buy" else "buy"
        assert order_error(run(pc.place_trigger_order("SOL", close_side, 1.0, sl, is_tp=False))) is None
        pc.close()

        t0 = int(clock.time() * 1000) + 60_000
        info.candles[("SOL", "1m")] = [
            {"t": t0, "T": t0 + 59_999, "o": str(o), "h": str(h), "l": str(l), "c": str(c)}
        ]
        clock.advance(180)
        pc2 = PaperClient(
            account_path=acct, info=info, clock_fn=clock.time, monotonic_fn=clock.monotonic,
        )
        try:
            assert run(pc2.get_open_positions()) == {}
            fills = run(pc2.get_closing_fills("SOL", 0))
            assert len(fills) == 1 and fills[0]["px"] == pytest.approx(o)
        finally:
            pc2.close()


def test_available_margin_subtracts_open_position_initial_margin(tmp_path):
    """Catches 'available margin ignores positions'."""
    pc, info, _ = make_paper(tmp_path, balance=500.0)
    try:
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 2.0)).success  # $200 notional -> $40 IM at 5x
        equity, available = run(pc.get_equity())
        assert available == pytest.approx(equity - 40.0)
        assert available < equity
    finally:
        pc.close()


# ---------------------------------------------------------------------------
# Round 2 tests: live sleep/outage gaps (G), funding backoff/give-up (H),
# and gapped vs continuous property check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["sleep", "outage", "sleep_then_quit", "outage_then_quit", "order_after_sleep"])
def test_live_gap_catch_up_sleep_outage_quit_and_order_before_match(tmp_path, mode):
    """Covers Round 2 G: gaps > 90s while running (sleep, outage, sleep/outage
    then quit, or placing an order after sleep) replay stops/funding/liquidation;
    normal 30s polling never triggers candle catch-up."""
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 60)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)
    info.set_price("ETH", 1000.0)

    candle_calls = [0]
    real_cs = info.candles_snapshot

    def counting_candles(*args):
        candle_calls[0] += 1
        return real_cs(*args)

    info.candles_snapshot = counting_candles
    acct = tmp_path / f"gap-{mode}.json"
    pc = PaperClient(
        account_path=acct, starting_balance=1000.0, info=info,
        clock_fn=clock.time, monotonic_fn=clock.monotonic,
    )
    try:
        assert run(pc.place_market_order("SOL", "buy", 5.0)).success
        assert order_error(run(pc.place_trigger_order("SOL", "sell", 5.0, 95.0, is_tp=False))) is None
        run(pc.get_equity())

        # Normal running at app.py's 30s ACCOUNT_SYNC_INTERVAL (and up to 60s)
        # must NEVER trigger candle catch-up.
        for _ in range(10):
            clock.advance(app_module.ACCOUNT_SYNC_INTERVAL)
            run(pc.get_equity())
        assert candle_calls[0] == 0

        s = int(clock.time() * 1000)
        bars = [
            {
                "t": (s // 60_000) * 60_000 + k * 60_000,
                "T": (s // 60_000) * 60_000 + k * 60_000 + 59_999,
                "o": "100", "h": "100", "l": "80" if k == 60 else "100", "c": "100",
            }
            for k in range(122)
        ]

        if mode in ("outage", "outage_then_quit"):
            real_meta = info.meta_and_asset_ctxs
            info.meta_and_asset_ctxs = lambda *a: (_ for _ in ()).throw(ConnectionError("down"))
            for _ in range(120):
                clock.advance(60)
                with pytest.raises(ExchangeUnavailable):
                    run(pc.get_equity())
            info.meta_and_asset_ctxs = real_meta
            assert candle_calls[0] == 0  # outage did not burn candle calls or advance active time
        else:
            clock.advance(7200)
            # Placing/cancelling orders after a sleep must NOT mask the gap!
            run(pc.place_trigger_order("ETH", "sell", 0.1, 900.0, is_tp=False))
            run(pc.cancel_all_orders("ETH"))

        info.candles[("SOL", "1m")] = bars

        if mode in ("sleep_then_quit", "outage_then_quit"):
            pc.close()
            pc = PaperClient(
                account_path=acct, info=info, clock_fn=clock.time, monotonic_fn=clock.monotonic
            )
            run(pc.get_equity())
            assert pc._positions == {}
        elif mode == "order_after_sleep":
            # Placing a new order after sleep must replay SOL's gap stop BEFORE matching ETH!
            res = run(pc.place_market_order("ETH", "buy", 0.1))
            assert res.success
            assert "SOL" not in pc._positions and "ETH" in pc._positions
        else:
            run(pc.get_equity())
            assert pc._positions == {}
    finally:
        pc.close()


def test_unpublished_funding_backs_off_and_gives_up_with_record(
    tmp_path, monkeypatch, enabled_strategies
):
    """Covers Round 2 H: exponential backoff caps funding requests, and missing
    hours are abandoned with log + decision record on later hour, delisting, or 24h."""
    # 1. Backoff over 1h of 3s polling stays far below 200 weight/min.
    base_hour = (1_800_000_000 // 3600) * 3600
    clock = SimClock(start=base_hour + 3590)
    info = FakeMainnetInfo(now_fn=clock.time)
    info.set_price("SOL", 100.0)
    reqs = [0]

    def empty_funding(*_a):
        reqs[0] += 1
        return []

    info.funding_history = empty_funding
    pc, _, _ = make_paper(tmp_path, balance=1000.0, info=info, clock=clock, name="h-backoff.json")
    try:
        assert run(pc.place_market_order("SOL", "buy", 5.0)).success
        clock.advance(15)
        for _ in range(1200):
            clock.advance(3)
            run(pc.get_equity())
        # Exponential backoff (5->10->20->40->80->160->300s) makes ~18 requests/h (~6 weight/min).
        assert reqs[0] <= 25
    finally:
        pc.close()

    # 2. Give up when a later hour is published (with log, decision record, unsettled cleared).
    clock2 = SimClock(start=base_hour + 3000)
    monkeypatch.setattr(time, "time", clock2.time)
    monkeypatch.setattr(time, "monotonic", clock2.monotonic)
    sf = tmp_path / "state-paper.json"
    monkeypatch.setenv("HYPERAGENT_STATE_FILE", str(sf))
    monkeypatch.setattr(config, "MODE", "paper")
    monkeypatch.setattr(config, "PAPER_BALANCE", 1000.0)
    monkeypatch.setattr(app_module.RegimeDetector, "update", lambda self, s: asyncio.sleep(0))

    info2 = FakeMainnetInfo(now_fn=clock2.time)
    info2.set_price("SOL", 100.0)
    monkeypatch.setattr(
        PaperClient,
        "_init_info_with_retries",
        staticmethod(lambda url, session, max_retries=3: info2),
    )
    app = app_module.HyperAgentApp()
    try:
        app.state.is_running = True
        app._account_cycle()
        assert app._handle_signal(Signal("SOL", "LONG", "momentum", 75, "HIGH", "h", timestamp=clock2.time())) is None
        clock2.advance(601)  # 01:00:01
        run(app.risk.force_close(["SOL"]))
        app._account_cycle()
        assert "funding" in app.state.trade_history[0].unsettled

        # Hour 02:00 is published, but hour 01:00 is absent -> give up on 01:00!
        h2_ms = int((base_hour + 7200) * 1000)
        info2.funding["SOL"] = [{"coin": "SOL", "fundingRate": "0.0001", "time": h2_ms + 5}]
        clock2.advance(3600)
        app._account_cycle()

        assert app.client._pending_funding == {}
        assert "funding" not in app.state.trade_history[0].unsettled
        assert any("Giving up on missing funding rate" in l for l in app.state.log_lines)
        rec_files = list(tmp_path.glob("records-paper-*.jsonl"))
        records = [json.loads(line) for line in rec_files[0].read_text().splitlines() if line.strip()]
        missing_recs = [r for r in records if r["event"] == "funding_missing"]
        assert len(missing_recs) == 1 and missing_recs[0]["reason"] == "later_hour_published"
        assert generate_report(state_file=sf, mode="paper").agrees_to_cent is True
    finally:
        app.client.close()

    # 3. Give up on delisted coin and on 24h timeout.
    for case in ("delisted", "timeout24h"):
        c3 = SimClock(start=base_hour + 3590)
        i3 = FakeMainnetInfo(now_fn=c3.time)
        i3.set_price("SOL", 100.0)
        p3, _, _ = make_paper(tmp_path, balance=1000.0, info=i3, clock=c3, name=f"h-{case}.json")
        try:
            assert run(p3.place_market_order("SOL", "buy", 1.0)).success
            c3.advance(15)
            run(p3.get_equity())
            assert len(p3._pending_funding) == 1
            if case == "delisted":
                i3.universe[0]["isDelisted"] = True
                p3._universe_expires = 0.0
                c3.advance(15)
                run(p3.get_equity())
                assert p3._pending_funding == {}
                assert p3._abandoned_funding[-1]["reason"] == "coin_delisted"
            else:
                run(p3.close_position("SOL"))
                c3.advance(24 * 3600)
                run(p3.get_equity())
                assert p3._pending_funding == {}
                assert p3._abandoned_funding[-1]["reason"] == "funding_timeout_24h"
        finally:
            p3.close()


def test_property_live_sleep_and_outage_gaps_match_continuous_stops(tmp_path, monkeypatch):
    """Property test: across 60 seeded random candle trajectories with live sleep
    and outage gaps, every stop crossed by the candles is applied (matching the
    no-gap reference) and money is conserved to the cent."""
    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    rng = random.Random(20261226)
    base_hour = (1_800_000_000 // 3600) * 3600

    for trial in range(60):
        side = rng.choice(["buy", "sell"])
        is_long = side == "buy"
        entry = 100.0
        sl_dist = rng.uniform(0.02, 0.08)
        tp_dist = rng.uniform(0.03, 0.10)
        sl_px = round(entry * (1 - sl_dist if is_long else 1 + sl_dist), 2)
        tp_px = round(entry * (1 + tp_dist if is_long else 1 - tp_dist), 2)

        # Build 40 1-minute candles with realistic random moves and occasional wicks.
        start_sec = base_hour + 60
        t0 = int(start_sec * 1000)
        px = entry
        bars = []
        stop_crossed = False
        for m in range(1, 41):
            o = px
            step = rng.uniform(-0.025, 0.025)
            c = max(20.0, round(o * (1 + step), 2))
            wick_up = rng.uniform(0.0, 0.03)
            wick_dn = rng.uniform(0.0, 0.03)
            h = round(max(o, c) * (1 + wick_up), 2)
            l = max(10.0, round(min(o, c) * (1 - wick_dn), 2))
            bars.append({
                "t": t0 + m * 60_000, "T": t0 + m * 60_000 + 59_999,
                "o": str(o), "h": str(h), "l": str(l), "c": str(c),
            })
            if (is_long and l <= sl_px) or ((not is_long) and h >= sl_px):
                stop_crossed = True
            px = c

        gap_start = rng.randint(2, 15)
        gap_end = rng.randint(gap_start + 5, 38)
        gap_kind = rng.choice(["sleep", "outage"])

        def run_path(with_gap: bool):
            clk = SimClock(start=start_sec)
            inf = FakeMainnetInfo(now_fn=clk.time)
            inf.set_price("SOL", entry)
            inf.candles[("SOL", "1m")] = bars
            acct = tmp_path / f"p-{trial}-{'gap' if with_gap else 'ref'}.json"
            pc = PaperClient(
                account_path=acct, starting_balance=1000.0, info=inf,
                clock_fn=clk.time, monotonic_fn=clk.monotonic,
            )
            try:
                assert run(pc.place_market_order("SOL", side, 2.0)).success
                close_side = "sell" if is_long else "buy"
                assert order_error(run(pc.place_trigger_order("SOL", close_side, 2.0, sl_px, is_tp=False))) is None
                assert order_error(run(pc.place_trigger_order("SOL", close_side, 2.0, tp_px, is_tp=True))) is None
                run(pc.get_equity())

                for m, b in enumerate(bars, start=1):
                    if with_gap and gap_start <= m < gap_end:
                        clk.advance(60)
                        if gap_kind == "outage":
                            real_meta = inf.meta_and_asset_ctxs
                            inf.meta_and_asset_ctxs = lambda *a: (_ for _ in ()).throw(ConnectionError("down"))
                            try:
                                run(pc.get_equity())
                            except ExchangeUnavailable:
                                pass
                            finally:
                                inf.meta_and_asset_ctxs = real_meta
                        continue

                    clk.advance(60)
                    # Outside any gap, both runs observe the candle's live price path
                    # (open, adverse extreme, favorable extreme, close). Inside a gap,
                    # with_gap sees nothing and must catch up from the 1m candles.
                    adv = float(b["l"]) if is_long else float(b["h"])
                    fav = float(b["h"]) if is_long else float(b["l"])
                    for obs in (float(b["o"]), adv, fav, float(b["c"])):
                        inf.set_price("SOL", obs)
                        pc._meta_cache = (0.0, None)
                        run(pc.get_equity())

                # Verify conservation of money.
                closed_pnl = sum(float(f["closedPnl"]) for f in pc._fills)
                fees = sum(float(f["fee"]) for f in pc._fills)
                liq_pen = sum(float(f.get("liquidation_penalty", "0.0")) for f in pc._fills)
                funding = sum(float(p["usdc"]) for p in pc._funding_payments)
                assert abs(pc._cash - (pc.starting_balance + closed_pnl - fees + funding - liq_pen)) < 1e-6
                return bool(pc._positions), [f["reason"] for f in pc._fills]
            finally:
                pc.close()

        ref_open, ref_reasons = run_path(with_gap=False)
        gap_open, gap_reasons = run_path(with_gap=True)
        # If the continuous run exited (or candles crossed the stop), the gapped
        # run MUST also have exited — never left open past a crossed stop!
        if stop_crossed or not ref_open:
            assert not gap_open, (trial, side, sl_px, tp_px, gap_start, gap_end, ref_reasons, gap_reasons)
        assert ref_open == gap_open, (trial, ref_reasons, gap_reasons)


def test_gap_replayed_by_two_threads_does_not_touch_a_newer_position(tmp_path):
    """A slow second replay must not apply old candles to a trade opened since."""
    pc, info, clock = make_paper(tmp_path, balance=1000.0)
    try:
        info.set_price("SOL", 100.0)
        assert run(pc.place_market_order("SOL", "buy", 5)).success
        run(pc.place_trigger_order("SOL", "sell", 5, 95.0))
        start = int(clock.time() * 1000) // 60_000 * 60_000
        clock.jump_wall(7200)  # what a sleeping Mac does: monotonic stands still
        bars = [
            {"t": start + k * 60_000, "T": start + k * 60_000 + 59_999, "o": "100",
             "h": "100", "l": "80" if k == 60 else "100", "c": "100"}
            for k in range(122)
        ]
        downloading, release = threading.Event(), threading.Event()

        def candles(*_args):
            if threading.current_thread().name == "slow":
                downloading.set()
                assert release.wait(10)
            return bars

        info.candles_snapshot = candles
        slow = threading.Thread(target=pc._step_live_sync, name="slow")
        slow.start()
        assert downloading.wait(10)
        assert run(pc.get_open_positions()) == {}  # stopped out by this thread's replay
        assert run(pc.place_market_order("SOL", "buy", 5)).success
        run(pc.place_trigger_order("SOL", "sell", 5, 95.0))
        release.set()
        slow.join(10)
        assert run(pc.get_open_positions())["SOL"]["szi"] == 5
        assert [f["reason"] for f in pc._fills] == ["order", "trigger_sl", "order"]
    finally:
        pc.close()
