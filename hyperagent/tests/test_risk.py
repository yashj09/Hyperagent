"""RiskManager on the real client against the fake Hyperliquid server."""

import threading
import time

import pytest

from hyperagent import config
from hyperagent.core.client import ExchangeUnavailable
from hyperagent.core.risk import RiskManager
from hyperagent.core.state import ActivePosition, AgentState, Signal
from hyperagent.core.store import load_state, save_state
from test_client import (  # noqa: F401 (fixtures)
    FEE, MIDS, ack, client, clock, hl, rate_limited, run,
)


@pytest.fixture
def risk(client):
    state = AgentState(account_value=1000.0)
    return RiskManager(client, state)


def open_position(risk, hl, coin="BTC", side="long", size=0.01, pair_id=None, on_exchange=True, age=3600):
    """A tracked position entered at the current mid, with its exchange twin."""
    price = MIDS[coin]
    sign = 1 if side == "long" else -1
    if on_exchange:
        hl.trade(coin, side == "long", size, price)
        hl.fills[-1]["time"] -= age * 1000
    pos = ActivePosition(
        coin=coin, side=side, entry_price=price, current_price=price, size=size,
        stop_loss_price=price * (1 - sign * 0.02), take_profit_price=price * (1 + sign * 0.035),
        trailing_stop_price=price * (1 - sign * 0.015), high_water_mark=price,
        signal=Signal(coin, side.upper(), "test", 75, "HIGH", ""), entry_time=time.time() - age,
        pair_id=pair_id,
    )
    risk.state.positions.append(pos)
    return pos


def move(risk, hl, coin, factor):
    hl.mids[coin] = MIDS[coin] * factor
    risk.update_position_prices(run(risk.client.get_exchange_prices()))


def net(gross, *notionals):
    return pytest.approx(gross - sum(notionals) * FEE)


# -- opening ------------------------------------------------------------


@pytest.mark.parametrize("coin", ["BTC", "ETH", "SOL", "DOGE"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_native_stops_are_accepted(risk, hl, coin, side):
    pos = open_position(risk, hl, coin, side, risk.client.format_size(100 / MIDS[coin], coin))
    assert run(risk.on_position_opened(pos)) is True
    stop = next(o for o in hl.orders if o["tpsl"] == "sl")
    widened = 0.02 * config.NATIVE_STOP_WIDEN_MULT * (1 if side == "long" else -1)
    assert float(stop["triggerPx"]) == pytest.approx(MIDS[coin] * (1 - widened), rel=1e-4)


def test_rejected_native_stop_is_reported(risk, hl):
    pos = open_position(risk, hl)
    reject = ack({"error": "Invalid TP/SL price."})
    hl.script["order"] = [reject, reject]
    assert run(risk.on_position_opened(pos)) is False
    assert "Invalid TP/SL price" in risk.state.log_lines[-1]


def test_native_stop_is_retried_once_and_tp_failure_is_not_fatal(risk, hl):
    pos = open_position(risk, hl)
    reject = ack({"error": "Too many requests"})
    accept = ack({"resting": {"oid": 1}})
    hl.script["order"] = [reject, accept, reject, reject]  # SL, SL, both TPs
    assert run(risk.on_position_opened(pos)) is True
    assert not hl.orders and [a["orders"][0]["t"]["trigger"]["tpsl"] for a in hl.sent("order")] == [
        "sl", "sl", "tp", "tp"
    ]
    hl.script["order"] = [reject]
    assert run(risk.on_position_opened(pos)) is True
    assert [o["tpsl"] for o in hl.orders] == ["sl", "tp"]


def test_unanswered_native_stop_does_not_count_as_placed(risk, hl):
    pos = open_position(risk, hl)
    hl.script["order"] = [ConnectionError("reset")] * 2
    assert run(risk.on_position_opened(pos)) is False


@pytest.mark.parametrize("price,native", [(70.0, 67.9), (30.0, 29.1), (110.0, 97.0)])
def test_native_stop_of_an_adopted_position_follows_its_software_stop(risk, hl, price, native):
    pos = open_position(risk, hl, "SOL", size=1.0)
    pos.entry_price, pos.current_price = 100.0, price
    pos.stop_loss_price = min(100.0, price) * 0.98  # what app._adopt_position sets
    hl.mids["SOL"] = price
    assert run(risk.on_position_opened(pos))
    assert float(hl.orders[0]["triggerPx"]) == pytest.approx(native, rel=1e-4)


@pytest.mark.parametrize("side", ["long", "short"])
def test_very_wide_native_stop_stays_valid(risk, hl, side):
    pos = open_position(risk, hl, "SOL", side, 1.0)
    sign = 1 if side == "long" else -1
    pos.signal.stop_loss_pct = 0.7
    pos.stop_loss_price = pos.entry_price * (1 - sign * 0.7)
    assert run(risk.on_position_opened(pos))
    trigger = float(hl.orders[0]["triggerPx"])
    assert 0 < trigger and sign * trigger < sign * pos.stop_loss_price


# -- closing ------------------------------------------------------------


def lost_connection(hl):
    hl.script["order"] = [ConnectionError("reset")]


def state_unknown(hl):
    hl.fail["clearinghouseState"] = [rate_limited()]


def rejected(hl):
    hl.script["order"] = [ack({"error": "Order could not immediately match"})]


@pytest.mark.parametrize("failure", [lost_connection, state_unknown, rejected])
def test_failed_close_changes_nothing_and_is_retried(risk, hl, clock, failure):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    failure(hl)
    messages = run(risk.force_close())
    assert "ERROR" in messages[-1]
    assert risk.state.positions == [pos] and not risk.state.trade_history
    assert risk.state.daily_pnl == 0 and len(hl.orders) == 2 and not risk.state.closing

    clock.advance(3)
    run(risk.check_trailing_stops())  # no stop is hit: the kill itself is retried
    assert not risk.state.positions and not hl.positions and not hl.orders
    assert [t.exit_reason for t in risk.state.trade_history] == ["manual"]


def test_close_books_net_pnl_and_fees(risk, hl):
    open_position(risk, hl, "SOL", "short", 2.0)
    hl.mids["SOL"] = 57.894
    run(risk.force_close(["SOL"]))
    trade = risk.state.trade_history[0]
    assert trade.pnl == net(2.0, 2 * 58.894, 2 * 57.894) == pytest.approx(risk.state.daily_pnl)
    assert trade.fees == pytest.approx((58.894 + 57.894) * 2 * FEE)


def test_a_win_smaller_than_the_fees_is_a_loss(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    hl.mids["SOL"] = 58.9
    run(risk.force_close())
    assert risk.state.trade_history[0].pnl < 0 and risk.state.winning_trades == 0


def test_partial_close_keeps_and_retries_the_remainder(risk, hl, clock):
    pos = open_position(risk, hl, "SOL", size=2.0)
    run(risk.on_position_opened(pos))
    hl.fill_ratio = 0.25
    run(risk.force_close())
    assert risk.state.positions == [pos] and pos.size == 1.5
    assert len(hl.orders) == 2, "the remainder must keep its native stops"
    assert risk.state.trade_history[0].size == 0.5
    hl.fill_ratio = 1.0
    clock.advance(3)
    run(risk.check_trailing_stops())
    assert not risk.state.positions and not hl.orders
    assert sum(t.size for t in risk.state.trade_history) == 2.0


@pytest.mark.parametrize("side,factor,reason", [
    ("long", 0.984, "trailing_stop"), ("long", 0.97, "stop_loss"), ("long", 1.04, "take_profit"),
    ("short", 1.016, "trailing_stop"), ("short", 1.03, "stop_loss"), ("short", 0.96, "take_profit"),
    ("long", 0.99, None), ("short", 1.01, None),
])
def test_software_exits(risk, hl, side, factor, reason):
    open_position(risk, hl, "ETH", side, 0.1)
    move(risk, hl, "ETH", factor)
    messages = run(risk.check_trailing_stops())
    assert [t.exit_reason for t in risk.state.trade_history] == ([reason] if reason else [])
    assert any("[STOP-LOSS TRIGGERED]" in m for m in messages) == (reason in ("stop_loss", "trailing_stop"))


def test_hard_stop_works_without_a_usable_trailing_stop(risk, hl):
    pos = open_position(risk, hl, "ETH", "long", 0.1)
    pos.trailing_stop_price = MIDS["ETH"] * 0.8
    move(risk, hl, "ETH", 0.979)
    run(risk.check_trailing_stops())
    assert risk.state.trade_history[0].exit_reason == "stop_loss"


def test_trailing_stop_is_exact_for_tiny_prices(risk, hl):
    pos = open_position(risk, hl, "TINY", size=50000)
    move(risk, hl, "TINY", 1.02)
    assert pos.trailing_stop_price == pytest.approx(0.0012 * 1.02 * 0.985, rel=1e-9)
    risk.update_position_prices({"TINY": 0.0})
    risk.update_position_prices({"TINY": float("nan")})
    assert pos.current_price == pytest.approx(0.0012 * 1.02)


def test_pair_closes_together_and_a_failed_leg_is_retried(risk, hl, clock):
    open_position(risk, hl, "ETH", "long", 0.1, pair_id="p")
    sibling = open_position(risk, hl, "BTC", "short", 0.003, pair_id="p")
    loner = open_position(risk, hl, "SOL", "long", 2.0)

    def btc_fails(action):
        if action["orders"][0]["a"] == 1:
            raise ConnectionError("reset")

    hl.on_order = btc_fails
    move(risk, hl, "ETH", 0.97)
    run(risk.check_trailing_stops())
    assert risk.state.positions == [sibling, loner]
    hl.on_order = None
    clock.advance(3)
    run(risk.check_trailing_stops())  # BTC itself never hit a stop
    assert risk.state.positions == [loner]
    assert [t.exit_reason for t in risk.state.trade_history] == ["stop_loss", "pair_sibling"]


def test_concurrent_closes_record_once(risk, hl):
    pos = open_position(risk, hl)
    in_flight, go_on = threading.Event(), threading.Event()

    def block(action):
        in_flight.set()
        assert go_on.wait(5)
        assert not risk.state._lock._is_owned()

    hl.on_order = block
    first = threading.Thread(target=lambda: run(risk.close_positions([pos], "RISK", "stop_loss")))
    first.start()
    assert in_flight.wait(5)
    assert risk.state.closing == {"BTC"} and not risk.is_cooled_down("BTC")
    kill = run(risk.force_close())
    run(risk.sync_with_exchange())
    go_on.set()
    first.join(5)
    late = run(risk.close_positions([pos], "KILL", "manual"))
    assert "already" in kill[-1] and "already" in late[-1]
    assert len(hl.sent("order")) == 1 and len(risk.state.trade_history) == 1
    assert not risk.state.closing


def test_breaching_positions_close_side_by_side(risk, hl):
    """Each close needs all the others to be in flight at the same time."""
    sizes = {"BTC": 0.01, "ETH": 0.1, "SOL": 2.0, "DOGE": 1000, "TINY": 50000}
    for coin, size in sizes.items():
        open_position(risk, hl, coin, size=size)
        hl.mids[coin] = MIDS[coin] * 0.95
    hl.mids["SOL"] = 0.0  # no price for this one: its close fails
    risk.update_position_prices(dict(hl.mids, SOL=50.0))
    together = threading.Barrier(4, timeout=5)
    hl.on_order = lambda action: together.wait()
    hl.fail["userFillsByTime"] = hl.fail["userFunding"] = AssertionError("must not delay exits")
    run(risk.check_trailing_stops())
    assert [p.coin for p in risk.state.positions] == ["SOL"] and set(hl.positions) == {"SOL"}
    assert len(risk.state.trade_history) == 4 and not risk.state.closing


def attempts(risk, hl, clock, seconds):
    """How often a close is sent while the stop monitor polls for this long."""
    before = len(hl.sent("order"))
    for _ in range(seconds // 3):
        clock.advance(3)
        run(risk.check_trailing_stops())
    return len(hl.sent("order")) - before


def test_close_that_cannot_fill_backs_off(risk, hl, clock):
    pos = open_position(risk, hl)
    hl.fill_ratio = 0.0
    move(risk, hl, "BTC", 0.984)
    run(risk.check_trailing_stops())
    assert attempts(risk, hl, clock, 93) == 5  # after 3, 6, 12, 24 and 48 seconds
    assert attempts(risk, hl, clock, 600) == 10  # then once a minute
    sent = len(hl.sent("order"))
    assert run(risk.close_positions([pos], "RISK", "trailing_stop")) == []
    assert len(hl.sent("order")) == sent

    move(risk, hl, "BTC", 0.97)  # now the hard stop is hit as well
    run(risk.check_trailing_stops())
    run(risk.force_close())
    run(risk.force_close())
    assert len(hl.sent("order")) == sent + 3
    run(risk.check_trailing_stops())  # the stop is a different reason than the kill
    run(risk.check_trailing_stops())
    assert len(hl.sent("order")) == sent + 4, "retries after a kill back off too"

    hl.fill_ratio = 1.0
    run(risk.force_close())
    assert not risk.state.positions
    reopened = open_position(risk, hl)
    move(risk, hl, "BTC", 0.984)
    run(risk.check_trailing_stops())
    assert reopened not in risk.state.positions, "a new position must not inherit the wait"


def test_backoff_of_one_coin_does_not_hold_up_another(risk, hl, clock):
    open_position(risk, hl)
    hl.script["order"] = [ack({"error": "no"})]
    run(risk.force_close(["BTC"]))
    open_position(risk, hl, "ETH", size=0.1)
    move(risk, hl, "ETH", 0.97)
    run(risk.check_trailing_stops())
    assert [p.coin for p in risk.state.positions] == ["BTC"]


def test_cooldown_runs_from_the_exit(risk, hl, clock):
    open_position(risk, hl, "SOL", size=2.0)
    risk.state.last_trade_time["SOL"] = time.time() - 3600  # the entry
    run(risk.force_close())
    assert not risk.is_cooled_down("SOL")
    clock.advance(config.TRADE_COOLDOWN_DEFAULT)
    assert risk.is_cooled_down("SOL")


def test_partial_close_does_not_start_the_cooldown(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    hl.fill_ratio = 0.5
    run(risk.force_close())
    assert "SOL" not in risk.state.last_trade_time


def test_funding_and_real_fee_are_added_after_the_close(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    now = time.time()
    hl.pay_funding("SOL", 9.0, now - 7200)  # before we held it
    hl.pay_funding("SOL", 0.5, now - 1800)
    hl.pay_funding("BTC", 7.0, now - 1800)
    run(risk.force_close())
    trade = risk.state.trade_history[0]
    booked = trade.pnl
    assert booked < 0 and risk.state.winning_trades == 0
    hl.fills[-1]["fee"] = "0.01"

    hl.fail["userFunding"] = [rate_limited()]
    assert any("without funding" in m for m in run(risk.sync_with_exchange()))
    assert trade.pnl == booked
    for _ in range(2):  # added once
        run(risk.sync_with_exchange())
        saved = 2 * 58.894 * FEE - 0.01
        assert trade.pnl == pytest.approx(booked + 0.5 + saved) == risk.state.daily_pnl
        assert trade.fees == pytest.approx(2 * 58.894 * FEE + 0.01)
        assert risk.state.winning_trades == 1


def test_funding_of_yesterdays_close_does_not_count_today(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    hl.pay_funding("SOL", -0.5, time.time() - 1800)
    run(risk.force_close())
    booked = risk.state.trade_history[0].pnl
    risk.roll_daily(time.time() + 86400)
    run(risk._settle_costs())
    assert risk.state.trade_history[0].pnl == pytest.approx(booked - 0.5)
    assert risk.state.daily_pnl == 0.0


def confirm_flat(risk, clock):
    """Two syncs that see no position; the next one believes it."""
    for _ in range(2):
        assert not run(risk.sync_with_exchange())
        clock.advance(60)


def test_failed_cancel_is_surfaced_and_cleaned_up_by_sync(risk, hl, clock):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    hl.script["cancel"] = [{"status": "err", "response": "busy"}] * 2
    assert "WARNING" in run(risk.force_close())[-1]
    assert len(risk.state.trade_history) == 1 and not risk.state.positions
    confirm_flat(risk, clock)
    assert any("NOT" in m for m in run(risk.sync_with_exchange()))
    assert len(hl.orders) == 2
    run(risk.sync_with_exchange())
    assert not hl.orders


# -- native stops are kept in place ---------------------------------------


def stops(hl, coin):
    return [float(o["sz"]) for o in hl.orders if o["coin"] == coin and o["tpsl"] == "sl"]


@pytest.mark.parametrize("side", ["long", "short"])
def test_sync_protects_a_position_saved_before_its_stop_was_placed(risk, hl, side):
    open_position(risk, hl, "SOL", side, 3.39)
    for _ in range(3):
        run(risk.sync_with_exchange())
        assert stops(hl, "SOL") == [3.39]
    assert len(risk.state.positions) == 1


def test_sync_replaces_a_partly_filled_native_stop(risk, hl):
    pos = open_position(risk, hl, "SOL", size=3.39)
    run(risk.on_position_opened(pos))
    stop = next(o for o in hl.orders if o["tpsl"] == "sl")
    hl.orders.remove(stop)
    hl.order_log[stop["oid"]]["status"] = "filled"
    hl.trade("SOL", False, 1.0, 57.0)
    for _ in range(3):
        run(risk.sync_with_exchange())
        assert pos.size == 2.39 and stops(hl, "SOL") == [2.39]
    assert [o["sz"] for o in hl.orders if o["tpsl"] == "tp"] == ["3.39"]


def test_sync_replaces_a_stop_the_exchange_cancelled_or_shrank(risk, hl):
    pos = open_position(risk, hl, "SOL", size=2.0)
    run(risk.on_position_opened(pos))
    stop = next(o for o in hl.orders if o["tpsl"] == "sl")
    stop["sz"] = hl.order_log[stop["oid"]]["order"]["sz"] = "0.5"
    run(risk.sync_with_exchange())
    assert stops(hl, "SOL") == [0.5, 2.0]
    hl.orders.clear()
    for known in hl.order_log.values():
        known["status"] = "reduceOnlyCanceled"
    run(risk.sync_with_exchange())
    run(risk.sync_with_exchange())
    assert stops(hl, "SOL") == [2.0]


@pytest.mark.parametrize("change", [
    {"side": "B"}, {"reduceOnly": False}, {"orderType": "Stop Limit"}, {"coin": "ETH"},
    {"orderType": "Take Profit Market"},
])
def test_only_a_closing_reduce_only_stop_protects(risk, hl, change):
    pos = open_position(risk, hl, "SOL", size=2.0)
    run(risk.client.place_trigger_order("SOL", "sell", 2.0, 57.0))
    hl.orders[0].update(change)
    run(risk.sync_with_exchange())
    assert len([o for o in hl.orders if o["oid"] != 101]) == 1 and risk.state.positions == [pos]


def test_position_wide_stop_protects_although_its_size_is_zero(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    run(risk.client.place_trigger_order("SOL", "sell", 2.0, 57.0))
    hl.orders[0].update(sz="0.0", origSz="0.0", isPositionTpsl=True)
    run(risk.sync_with_exchange())
    assert len(hl.orders) == 1


def test_stop_missing_from_the_open_orders_is_not_stacked(risk, hl, clock):
    pos = open_position(risk, hl, "SOL", size=2.0)
    run(risk.on_position_opened(pos))
    hl._info_frontendOpenOrders = lambda p, testnet: []
    for _ in range(3):  # the order itself says it is open
        run(risk.sync_with_exchange())
        clock.advance(60)
    assert stops(hl, "SOL") == [2.0]
    hl.order_log.clear()  # not even that is visible
    pos = open_position(risk, hl, "ETH", size=0.1)
    run(risk.on_position_opened(pos))
    hl.order_log.clear()
    run(risk.sync_with_exchange())
    assert stops(hl, "ETH") == [0.1] and pos in risk.state.positions


def test_refused_stop_closes_the_position(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    hl.script["order"] = [ack({"error": "Invalid TP/SL price. asset=0"})] * 2
    run(risk.sync_with_exchange())
    assert not hl.positions and not risk.state.positions
    assert risk.state.trade_history[0].exit_reason == "no_native_stop"


def test_unreachable_exchange_never_closes_a_position_for_its_stop(risk, hl):
    pos = open_position(risk, hl, "SOL", size=2.0)
    hl.fail["order"] = ConnectionError("reset")
    run(risk.sync_with_exchange())
    hl.fail = {"frontendOpenOrders": rate_limited()}
    run(risk.sync_with_exchange())
    assert risk.state.positions == [pos] and not hl.orders
    hl.fail = {}
    run(risk.sync_with_exchange())
    assert stops(hl, "SOL") == [2.0]


def test_fresh_position_the_exchange_does_not_show_yet_is_left_alone(risk, hl):
    pos = open_position(risk, hl, "SOL", on_exchange=False, age=1)
    run(risk.sync_with_exchange())
    assert risk.state.positions == [pos] and not hl.sent("order")


# -- sync ---------------------------------------------------------------


def test_sync_books_a_native_stop_with_real_fills(risk, hl):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    hl.trade("BTC", False, 0.004, 45000.0)
    hl.trade("BTC", False, 0.006, 44000.0)
    hl.fills[-1]["fee"] = "0.5"
    run(risk.sync_with_exchange())
    trade = risk.state.trade_history[0]
    assert trade.exit_reason == "exchange" and trade.exit_price == pytest.approx(44400.0)
    fees = 0.5 + 0.004 * 45000 * FEE + 0.01 * 47099.5 * FEE
    assert trade.pnl == pytest.approx((44400 - 47099.5) * 0.01 - fees) == risk.state.daily_pnl
    assert not risk.state.positions and not hl.orders


def test_sync_closes_the_sibling_of_a_vanished_leg(risk, hl):
    open_position(risk, hl, "ETH", "long", 0.1, pair_id="p")
    open_position(risk, hl, "BTC", "short", 0.003, pair_id="p")
    hl.trade("ETH", False, 0.1, 1400.0)
    run(risk.sync_with_exchange())
    assert not risk.state.positions and not hl.positions


def test_sync_adopts_a_reduction_and_never_books_a_fill_twice(risk, hl):
    pos = open_position(risk, hl, "SOL", size=2.0)
    hl.trade("SOL", False, 0.5, 60.0)
    run(risk.sync_with_exchange())
    assert pos.size == 1.5 and risk.state.trade_history[0].pnl == net(0.553, 0.5 * 58.894, 0.5 * 60)
    run(risk.sync_with_exchange())
    assert len(risk.state.trade_history) == 1
    hl.trade("SOL", False, 1.5, 61.0)
    hl.fills[-1]["time"] += 1
    run(risk.sync_with_exchange())
    assert risk.state.trade_history[1].exit_price == pytest.approx(61.0)


def test_sync_flags_unmanaged_positions_and_forgets_them_when_gone(risk, hl):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    hl.trade("ETH", True, 1.0, 1500.0)
    hl.trade("BTC", False, 0.03, 47000.0)  # flips our long
    assert len(run(risk.sync_with_exchange())) == 3
    assert risk.state.untracked_coins == {"BTC", "ETH"}
    assert not risk.state.positions and risk.state.trade_history[0].size == 0.01
    assert len(hl.orders) == 2, "orders of a live position we do not manage are not ours to cancel"
    assert run(risk.sync_with_exchange()) == []  # logged once
    hl.positions.clear()
    run(risk.sync_with_exchange())
    assert risk.state.untracked_coins == set()


@pytest.mark.parametrize("kind", ["clearinghouseState", "userFillsByTime"])
def test_sync_changes_nothing_when_the_exchange_is_unavailable(risk, hl, kind):
    pos = open_position(risk, hl)
    hl.positions.clear()
    risk.state.untracked_coins = {"ETH"}
    hl.fail[kind] = rate_limited()
    with pytest.raises(ExchangeUnavailable):
        run(risk.sync_with_exchange())
    assert risk.state.positions == [pos] and risk.state.untracked_coins == {"ETH"}
    assert not risk.state.trade_history


def test_sync_ignores_a_position_opened_while_it_was_reading(risk, hl):
    original = hl._info_clearinghouseState

    def stale(p, testnet):
        answer = original(p, testnet)
        open_position(risk, hl, age=0)
        return answer

    hl._info_clearinghouseState = stale
    run(risk.sync_with_exchange())
    assert len(risk.state.positions) == 1 and not risk.state.trade_history


def test_sync_does_not_flag_a_position_closed_while_it_was_reading(risk, hl):
    pos = open_position(risk, hl)
    original = hl._info_clearinghouseState

    def stale(p, testnet):
        answer = original(p, testnet)
        risk.state.positions.remove(pos)  # what a close in another thread does
        return answer

    hl._info_clearinghouseState = stale
    assert run(risk.sync_with_exchange()) == [] and not risk.state.untracked_coins


@pytest.mark.parametrize("age", [1, 3600])
def test_missing_position_without_fills(risk, hl, clock, age):
    """Its absence alone proves nothing until it was seen often and long enough."""
    pos = open_position(risk, hl, on_exchange=False, age=age)
    for _ in range(4):
        run(risk.sync_with_exchange())
        run(risk.force_close())
        assert risk.state.positions == [pos] and not risk.state.trade_history
        clock.advance(29)
    clock.advance(5)
    run(risk.sync_with_exchange())
    assert not risk.state.positions and len(risk.state.trade_history) == 1


@pytest.mark.parametrize("act", ["sync_with_exchange", "force_close"])
def test_one_lagging_answer_costs_neither_position_nor_stops(risk, hl, clock, act):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    live, hl.positions = hl.positions, {}
    for _ in range(3):
        run(getattr(risk, act)())
        clock.advance(20)
    assert risk.state.positions == [pos] and len(hl.orders) == 2
    assert not risk.state.trade_history and risk.state.daily_pnl == 0
    hl.positions = live
    run(risk.sync_with_exchange())
    if act == "force_close":  # the kill is still pending and goes through now
        run(risk.check_trailing_stops())
        assert not hl.positions and not risk.state.positions
        return
    hl.positions = {}  # a second outage counts from the start
    clock.advance(100)
    for _ in range(3):
        run(risk.sync_with_exchange())
    assert risk.state.positions == [pos] and len(hl.orders) == 2


def vanish(risk, hl, clock):
    """Without fills, until it is booked by estimate."""
    hl.positions.clear()
    for _ in range(6):
        run(risk.sync_with_exchange())
        clock.advance(30)
    assert not risk.state.positions


@pytest.mark.parametrize("side", ["long", "short"])
def test_estimate_is_conservative_and_corrected_by_late_fills(risk, hl, clock, side):
    pos = open_position(risk, hl, "SOL", side, 2.0)
    run(risk.on_position_opened(pos))
    sign = 1 if side == "long" else -1
    price = 58.894 * (1 - sign * 0.1)
    hl.trade("SOL", side == "short", 2.0, price)
    late = [hl.fills.pop()]
    vanish(risk, hl, clock)
    (trade,) = risk.state.trade_history
    assert trade.pnl == net(-2 * 58.894 * 0.03, 2 * 58.894, 2 * trade.exit_price)
    assert trade.pnl == pytest.approx(risk.state.daily_pnl)
    assert stops(hl, "SOL") == [2.0], "no fill has proved the close"
    clock.advance(config.TRADE_COOLDOWN_DEFAULT)
    assert not risk.is_cooled_down("SOL")

    hl.fills += late
    for _ in range(2):
        run(risk.sync_with_exchange())
        assert trade.pnl == net(-2 * 58.894 * 0.1, 2 * 58.894, 2 * price)
        assert trade.pnl == pytest.approx(risk.state.daily_pnl) and trade.exit_price == price
    assert not hl.orders and risk.is_cooled_down("SOL")
    assert len(risk.state.trade_history) == 1


def test_estimate_without_any_fill_is_final_after_an_hour(risk, hl, clock):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    vanish(risk, hl, clock)
    booked = risk.state.daily_pnl
    clock.advance(3600)
    assert any("No fills found" in m for m in run(risk.sync_with_exchange()))
    run(risk.sync_with_exchange())
    assert not hl.orders and risk.is_cooled_down("BTC") and risk.state.daily_pnl == booked


def test_partial_native_stop_then_software_close_books_each_fill_once(risk, hl, clock):
    open_position(risk, hl, "SOL", size=2.0)
    hl.trade("SOL", False, 0.5, 50.0, oid=77)
    clock.advance(1)
    run(risk.force_close())  # closes the other 1.5 at 58.894
    clock.advance(3)
    run(risk.check_trailing_stops())
    assert not risk.state.positions
    assert [(t.size, t.exit_price) for t in risk.state.trade_history] == [
        (1.5, 58.894), (0.5, pytest.approx(50.0))]


def test_corrections_survive_a_restart(risk, hl, client, tmp_path):
    for coin, days in (("SOL", 0), ("ETH", 1)):
        open_position(risk, hl, coin, size=2.0)
        hl.pay_funding(coin, 0.5, time.time() - 1800)
        run(risk.force_close())
        risk.state.trade_history[-1].exit_time -= days * 86400
        risk.state.trade_history[-1].entry_time -= days * 86400
    hl.pay_funding("ETH", 0.25, time.time() - 86400 - 1800)
    hl.fills[-1]["fee"] = hl.fills[1]["fee"] = "0.0"
    save_state(risk.state, tmp_path / "s.json")
    again = AgentState(account_value=1000.0)
    assert load_state(again, tmp_path / "s.json")
    sol, eth = (t.pnl for t in again.trade_history)
    daily = again.daily_pnl
    for _ in range(2):
        run(RiskManager(client, again).sync_with_exchange())
        fee = 2 * 58.894 * FEE
        assert again.trade_history[0].pnl == pytest.approx(sol + 0.5 + fee)
        assert again.trade_history[1].pnl == pytest.approx(eth + 0.25 + 2 * 1518.75 * FEE)
        assert again.daily_pnl == pytest.approx(daily + 0.5 + fee), "ETH closed yesterday"


def test_funding_of_a_later_trade_is_not_added_to_an_earlier_one(risk, hl, clock):
    open_position(risk, hl, "SOL", size=2.0)
    hl.pay_funding("SOL", 0.5, time.time() - 1800)
    run(risk.force_close())
    booked = risk.state.trade_history[0].pnl
    clock.advance(7200)
    hl.pay_funding("SOL", 5.0, time.time() - 10)
    run(risk._settle_costs())
    assert risk.state.trade_history[0].pnl == pytest.approx(booked + 0.5)


def test_one_empty_answer_does_not_cancel_the_stops_of_an_unmanaged_position(risk, hl, clock):
    hl.trade("ETH", True, 1.0, 1500.0)
    run(risk.client.place_trigger_order("ETH", "sell", 1.0, 1400.0))
    for _ in range(4):
        live, hl.positions = hl.positions, {}
        run(risk.sync_with_exchange())
        hl.positions = live
        run(risk.sync_with_exchange())
        clock.advance(60)
    assert stops(hl, "ETH") == [1.0]


def test_sync_leaves_tracked_and_manual_orders_alone(risk, hl, clock):
    pos = open_position(risk, hl)
    run(risk.on_position_opened(pos))
    hl.orders.append({"coin": "ETH", "oid": 7, "isTrigger": False, "reduceOnly": False})
    hl.orders.append({"coin": "ETH", "oid": 8, "isTrigger": True, "reduceOnly": True})
    confirm_flat(risk, clock)
    run(risk.sync_with_exchange())
    assert [o["oid"] for o in hl.orders if o["coin"] == "ETH"] == [7]
    assert len([o for o in hl.orders if o["coin"] == "BTC"]) == 2


# -- limits -------------------------------------------------------------


def test_unknown_equity_blocks_entries(risk):
    assert risk.check_total_exposure(50) and risk.check_daily_limits()
    risk.state.account_value = 0.0
    assert not risk.check_total_exposure(50)
    assert not risk.check_daily_limits()


def test_untracked_positions_count_as_exposure(risk, hl):
    open_position(risk, hl, "SOL", size=2.0)
    hl.trade("ETH", False, 10.0, 1500.0)
    run(risk.sync_with_exchange())
    assert risk.state.untracked_notional == pytest.approx(15187.5)
    assert not risk.check_total_exposure(50)
    hl.trade("SOL", True, 1.0, 58.0)  # someone added to ours: only the excess is new
    hl.trade("ETH", True, 10.0, 1500.0)
    hl.fail["allMids"] = [ConnectionError("dns")]  # falls back to the entry price
    run(risk.sync_with_exchange())
    entry = hl.positions["SOL"][1]
    assert risk.state.untracked_notional == pytest.approx(entry)
    assert risk.check_total_exposure(50)
    hl.trade("SOL", False, 1.0, 58.0)
    run(risk.sync_with_exchange())
    assert risk.state.untracked_notional == 0.0


def test_daily_pnl_resets_at_utc_midnight(risk):
    risk.state.daily_pnl = -200.0
    risk.roll_daily(1_800_000_000)  # 2027-01-15 08:00 UTC; first call only stamps
    assert risk.state.daily_pnl == -200.0 and risk.state.daily_date == "2027-01-15"
    risk.roll_daily(1_800_000_000 + 15 * 3600)
    assert risk.state.daily_pnl == -200.0
    risk.roll_daily(1_800_000_000 + 17 * 3600)
    assert risk.state.daily_pnl == 0.0 and risk.state.daily_date == "2027-01-16"


def test_open_losses_count_against_the_daily_limit_but_profits_do_not_help(risk, hl):
    pos = open_position(risk, hl)  # limit is 5% of 1000
    risk.state.daily_pnl = -30.0
    pos.unrealized_pnl = -15.0
    assert risk.check_daily_limits()
    pos.unrealized_pnl = -25.0
    assert not risk.check_daily_limits()
    risk.state.daily_pnl, pos.unrealized_pnl = -55.0, 500.0
    assert not risk.check_daily_limits()


# -- sizing -------------------------------------------------------------


def test_size_never_exceeds_the_cap(risk):
    risk.state.atr = {c: MIDS[c] * 0.001 for c in MIDS}  # calm market: scalar at its maximum
    for coin in ("BTC", "ETH", "SOL", "DOGE"):
        for step in range(200):
            price = MIDS[coin] * (1 + step / 173)
            size = risk.calculate_position_size(coin, price)
            assert 0 < size * price <= config.MAX_POSITION_SIZE_USD


def test_coarse_lots_are_skipped_instead_of_rounded_up_past_the_cap(risk):
    assert risk.calculate_position_size("TINY", 300.0) == 0.0


def test_orders_below_the_exchange_minimum_are_skipped(risk):
    config.MIN_POSITION_SIZE_USD = config.POSITION_SIZE_USD = 5
    assert risk.calculate_position_size("SOL", 58.0) == 0.0


def test_unlisted_coin_has_no_size(risk):
    assert risk.calculate_position_size("XRP", 0.76) == 0.0


def test_no_entry_on_a_coin_while_old_triggers_are_alive(risk, hl, clock):
    """A new position would be closed at the previous trade's stop or target."""
    run(risk.client.place_trigger_order("SOL", "sell", 1.0, MIDS["SOL"] * 0.9))
    assert risk.is_cooled_down("SOL")  # e.g. just restarted
    run(risk.sync_with_exchange())
    assert hl.orders and not risk.is_cooled_down("SOL")
    assert risk.is_cooled_down("BTC")


def test_failed_cancel_after_a_close_keeps_the_coin_blocked(risk, hl, clock, monkeypatch):
    async def fails(coin, oids=None):
        return False

    monkeypatch.setattr(risk.client, "cancel_all_orders", fails)
    assert "not cancelled" in run(risk._cancel_leftovers("SOL"))
    assert not risk.is_cooled_down("SOL")
