"""HyperLiquidClient against a fake Hyperliquid server.

The real SDK runs (order wires, signing, slippage); only its HTTP call is
replaced, so requests and responses have the shapes of the live API.
"""

import asyncio
import threading
import time
from decimal import Decimal

import pytest
from hyperliquid.api import API
from hyperliquid.utils.error import ClientError, ServerError

from hyperagent import config
from hyperagent.core import client as client_mod
from hyperagent.core.client import (
    ExchangeUnavailable, HyperLiquidClient, OrderOutcomeUnknown, order_error,
)

UNIVERSE = [  # deliberately not the mainnet order
    {"name": "SOL", "szDecimals": 2, "maxLeverage": 10},
    {"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
    {"name": "ETH", "szDecimals": 4, "maxLeverage": 25},
    {"name": "DOGE", "szDecimals": 0, "maxLeverage": 10},
    {"name": "TINY", "szDecimals": 0, "maxLeverage": 3, "onlyIsolated": True},
    {"name": "GONE", "szDecimals": 1, "maxLeverage": 10, "isDelisted": True},
]
MIDS = {"SOL": 58.894, "BTC": 47099.5, "ETH": 1518.75, "DOGE": 0.049406, "TINY": 0.0012, "GONE": 1.0}
FEE = 0.00045


def valid_price(px: str, sz_decimals: int) -> bool:
    d = Decimal(px).normalize()
    if d <= 0:
        return False
    if d == d.to_integral_value():
        return True
    return len(d.as_tuple().digits) <= 5 and -d.as_tuple().exponent <= 6 - sz_decimals


class FakeHL:
    """The testnet exchange plus mainnet market data, behind API.post()."""

    def __init__(self):
        self.mids = dict(MIDS)
        self.mainnet_mids = {k: v * 2 for k, v in MIDS.items()}  # must never price an order
        self.positions = {}  # coin -> [szi, entry]
        self.orders = []
        self.fills = []
        self.actions = []
        self.fill_ratio = 1.0
        self.abstraction = "default"
        self.margin = {"accountValue": "1000.0", "totalMarginUsed": "100.0"}
        self.spot = {"balances": []}
        self.fail = {}  # request type -> exception, or a list consumed per call
        self.script = {}  # action type -> list of canned responses / exceptions
        self.lose_response = False  # apply the order, then time out
        self.lose_order = False  # time out now; land() delivers the order later
        self.in_transit = []
        self.on_order = None
        self.funding = []
        self.order_log = {}  # oid and cloid -> what orderStatus answers
        self.payloads = []
        self.oid = 100
        self.skew = 0.0  # how far the exchange's clock is ahead of ours

    def now_ms(self):
        return int((time.time() + self.skew) * 1000)

    # -- transport ------------------------------------------------------

    def post(self, api, path, payload=None):
        kind = payload["action"]["type"] if path == "/exchange" else payload["type"]
        fail = self.fail.get(kind)
        if isinstance(fail, list):
            fail = fail.pop(0) if fail else None
        if fail is not None:
            raise fail
        testnet = "testnet" in api.base_url
        if path == "/exchange":
            assert testnet, "order sent to mainnet"
            self.payloads.append(payload)
            if self.lose_order and kind == "order":
                self.in_transit.append(payload)
                raise ServerError(502, "Bad Gateway")
            return self._deliver(payload)
        return getattr(self, "_info_" + kind)(payload, testnet)

    def _deliver(self, payload):
        if payload["expiresAfter"] and self.now_ms() > payload["expiresAfter"]:
            return {"status": "err", "response": "Action expired"}
        return self._action(payload["action"])

    def land(self):
        self.lose_order = False
        return [self._deliver(p) for p in self.in_transit]

    def _info_spotMeta(self, p, testnet):
        return {"universe": [], "tokens": []}

    def _info_meta(self, p, testnet):
        return {"universe": [dict(a) for a in UNIVERSE]}

    def _info_allMids(self, p, testnet):
        return {k: str(v) for k, v in (self.mids if testnet else self.mainnet_mids).items()}

    def _info_userAbstraction(self, p, testnet):
        return self.abstraction

    def _info_spotClearinghouseState(self, p, testnet):
        return self.spot

    def _info_clearinghouseState(self, p, testnet):
        assert testnet, "account read from mainnet"
        return {
            "marginSummary": self.margin,
            "assetPositions": [
                {"type": "oneWay", "position": {"coin": c, "szi": str(szi), "entryPx": str(px)}}
                for c, (szi, px) in self.positions.items()
            ],
            "time": self.now_ms(),
        }

    def _info_frontendOpenOrders(self, p, testnet):
        return [dict(o) for o in self.orders]

    def _info_userFillsByTime(self, p, testnet):
        return [f for f in self.fills if f["time"] >= p["startTime"]]

    def _info_orderStatus(self, p, testnet):
        known = self.order_log.get(p["oid"])
        return {"status": "order", "order": known} if known else {"status": "unknownOid"}

    def _info_userFunding(self, p, testnet):
        return [f for f in self.funding if p["startTime"] <= f["time"] <= p["endTime"]][:500]

    def pay_funding(self, coin, usdc, at):
        self.funding.append({
            "time": int(at * 1000), "hash": "0x0",
            "delta": {"type": "funding", "coin": coin, "usdc": str(usdc), "szi": "1.0",
                      "fundingRate": "0.0000125", "nSamples": None},
        })

    def log_order(self, o, status, left):
        coin = UNIVERSE[o["a"]]["name"]
        for key in {self.oid, o.get("c")} - {None}:
            self.order_log[key] = {
                "order": {"coin": coin, "side": "B" if o["b"] else "A", "sz": str(left),
                          "origSz": o["s"], "oid": self.oid, "cloid": o.get("c"),
                          "timestamp": self.now_ms()},
                "status": status, "statusTimestamp": self.now_ms(),
            }

    # -- matching -------------------------------------------------------

    def trade(self, coin, is_buy, size, price, oid=None, cloid=None):
        start, entry = self.positions.get(coin, [0.0, 0.0])
        signed = size if is_buy else -size
        end = round(start + signed, 8)
        closed = min(size, abs(start)) if start * signed < 0 else 0.0
        pnl = (price - entry) * closed * (1 if start > 0 else -1)
        if not closed:
            entry = (abs(start) * entry + size * price) / abs(end)
        elif start * end < 0:
            entry = price
        self.positions[coin] = [end, entry]
        if end == 0:
            del self.positions[coin]
        self.fills.append({
            "coin": coin, "px": str(price), "sz": str(size), "side": "B" if is_buy else "A",
            "time": self.now_ms(), "tid": len(self.fills) + 1, "startPosition": str(start), "closedPnl": str(pnl),
            "fee": str(price * size * FEE), "oid": oid or 1, "cloid": cloid,
        })

    def _action(self, action):
        self.actions.append(action)
        script = self.script.get(action["type"])
        if script:
            canned = script.pop(0)
            if isinstance(canned, Exception):
                raise canned
            return canned
        if action["type"] == "updateLeverage":
            return {"status": "ok", "response": {"type": "default"}}
        if action["type"] == "cancel":
            statuses = []
            for c in action["cancels"]:
                if any(o["oid"] == c["o"] for o in self.orders):
                    self.orders = [o for o in self.orders if o["oid"] != c["o"]]
                    statuses.append("success")
                else:
                    statuses.append({"error": "Order was never placed, already canceled, or filled."})
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": statuses}}}
        if self.on_order:
            self.on_order(action)
        status = self._order(action["orders"][0])
        if self.lose_response:
            raise ConnectionError("Read timed out.")
        return ack(status)

    def _order(self, o):
        asset = UNIVERSE[o["a"]]
        coin, size, price = asset["name"], float(o["s"]), float(o["p"])
        trigger = o["t"].get("trigger")
        for px in [o["p"]] + ([trigger["triggerPx"]] if trigger else []):
            if not valid_price(px, asset["szDecimals"]):
                return {"error": f"Price must be divisible by tick size. asset={o['a']}"}
        if size <= 0 or round(size, asset["szDecimals"]) != size:
            return {"error": f"Order has invalid size. asset={o['a']}"}
        self.oid += 1
        if trigger:
            self.orders.append({
                "coin": coin, "oid": self.oid, "isTrigger": True, "reduceOnly": o["r"],
                "triggerPx": trigger["triggerPx"], "limitPx": o["p"], "sz": o["s"], "origSz": o["s"],
                "tpsl": trigger["tpsl"], "side": "B" if o["b"] else "A", "isPositionTpsl": False,
                "orderType": "Take Profit Market" if trigger["tpsl"] == "tp" else "Stop Market",
            })
            self.log_order(o, "open", o["s"])
            return {"resting": {"oid": self.oid}}
        mid = self.mids[coin]
        if (price < mid) if o["b"] else (price > mid):
            self.log_order(o, "iocCancelRejected", o["s"])
            return {"error": f"Order could not immediately match against any resting orders. asset={o['a']}"}
        held = self.positions.get(coin, [0.0])[0]
        if o["r"]:
            if held == 0 or (held > 0) == o["b"]:
                return {"error": f"Reduce only order would increase position. asset={o['a']}"}
            size = min(size, abs(held))
        size = round(size * self.fill_ratio, asset["szDecimals"])
        if size == 0:
            self.log_order(o, "iocCancelRejected", o["s"])
            return {"error": f"Order could not immediately match against any resting orders. asset={o['a']}"}
        self.trade(coin, o["b"], size, mid, self.oid, o.get("c"))
        # A partly filled IOC ends as "filled", with the cancelled rest in sz.
        self.log_order(o, "filled", round(float(o["s"]) - size, 8))
        return {"filled": {"totalSz": str(size), "avgPx": str(mid), "oid": self.oid}}

    def sent(self, kind):
        return [a for a in self.actions if a["type"] == kind]


def ack(status):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [status]}}}


def rate_limited():
    return ClientError(429, None, "null", {"x": "y"})


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def hl(monkeypatch):
    server = FakeHL()
    monkeypatch.setattr(API, "post", lambda self, path, payload=None: server.post(self, path, payload))
    return server


@pytest.fixture
def client(hl):
    return HyperLiquidClient(private_key="0x" + "11" * 32)


class Clock:
    """Moves time.time() and time.monotonic() forward."""

    def __init__(self, monkeypatch):
        self.offset, wall, mono = 0.0, time.time, time.monotonic
        monkeypatch.setattr(time, "time", lambda: wall() + self.offset)
        monkeypatch.setattr(time, "monotonic", lambda: mono() + self.offset)

    def advance(self, seconds):
        self.offset += seconds


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


CLOID = "0x" + "ab" * 16


# -- formatting ---------------------------------------------------------


def test_prices_follow_the_tick_rule_for_every_magnitude(client):
    info = client.account_info
    for szd in range(0, 6):
        info.asset_to_sz_decimals[info.coin_to_asset["TINY"]] = szd
        price = 2.0 * 10 ** (szd - 5)  # from two units of the coarsest valid tick upward
        while price < 5_000_000:
            for wiggle in (1.0, 1.0123456789, 1.98765432, 3.3333333):
                raw = price * wiggle
                out = client.format_price(raw, "TINY")
                assert valid_price(f"{out:.8f}", szd), (raw, szd, out)
                assert abs(out - raw) <= max(raw * 5.1e-5, 0.5000001 * 10 ** (szd - 6)), (raw, szd, out)
            price *= 1.37


def test_known_prices(client):
    assert client.format_price(47099.53, "BTC") == 47100
    assert client.format_price(123456.4, "BTC") == 123456
    assert client.format_price(1518.756, "ETH") == 1518.8
    assert client.format_price(58.8941, "SOL") == 58.894
    assert client.format_price(0.0494067, "DOGE") == 0.049407


def test_sizes_round_down_to_the_lot(client):
    assert client.format_size(0.0019999, "BTC") == 0.00199
    assert client.format_size(999.9, "DOGE") == 999
    assert client.format_size(0.1 + 0.2, "ETH") == 0.3
    for lots in range(1, 3000):  # exact lots survive float noise
        assert client.format_size(lots * 0.01, "SOL") == lots / 100


def test_unlisted_coin_is_an_error_not_a_default(client):
    with pytest.raises(ValueError):
        client.format_size(1.0, "XRP")


# -- orders -------------------------------------------------------------


def test_open_uses_trading_network_price_and_slippage_once(client, hl):
    result = run(client.place_market_order("ETH", "buy", 0.01))
    assert result.success and result.executed_size == 0.01 and result.executed_price == 1518.75
    assert result.fee == pytest.approx(1518.75 * 0.01 * FEE)
    limit = float(hl.sent("order")[0]["orders"][0]["p"])
    assert limit == pytest.approx(1518.75 * (1 + config.SLIPPAGE_PCT), rel=1e-4)
    run(client.place_market_order("ETH", "sell", 0.01))
    limit = float(hl.sent("order")[1]["orders"][0]["p"])
    assert limit == pytest.approx(1518.75 * (1 - config.SLIPPAGE_PCT), rel=1e-4)


def test_partial_open_reports_what_filled(client, hl):
    hl.fill_ratio = 0.5
    assert run(client.place_market_order("SOL", "buy", 2.0)).executed_size == 1.0


REFUSALS = [
    ack({"error": "Insufficient margin to place order. asset=1"}),
    {"status": "err", "response": "User or API Wallet 0x0 does not exist."},
]
NO_ANSWERS = [
    ack({"filled": {"totalSz": "0.0", "avgPx": "0.0", "oid": 5}}),
    ack({"resting": {"oid": 5}}),
    {"status": "ok", "response": {"type": "order", "data": {"statuses": []}}},
    {"error": "Could not parse JSON: <html>"},
    None,
]


@pytest.mark.parametrize("response", REFUSALS + NO_ANSWERS)
def test_only_a_real_fill_is_a_success(client, hl, response):
    hl.script["order"] = [response]
    if response in REFUSALS:
        result = run(client.place_market_order("BTC", "buy", 0.001))
        assert not result.success and result.executed_size == 0 and result.error_message
    else:
        with pytest.raises(OrderOutcomeUnknown):
            run(client.place_market_order("BTC", "buy", 0.001))

    hl.trade("BTC", True, 0.001, 47000.0)
    run(client.place_trigger_order("BTC", "sell", 0.001, 46000.0))
    hl.script["order"] = [response]
    result = run(client.close_position("BTC"))
    assert not result.success and not result.already_flat and result.error_message
    assert len(hl.orders) == 1, "a failed close must not cost the position its native stop"


# -- lost entry replies ---------------------------------------------------


def lose_entry(client, hl, size=2.0):
    """Send an entry whose reply is lost, and return when it was recorded."""
    created_at = time.time()
    with pytest.raises(OrderOutcomeUnknown):
        run(client.place_market_order("SOL", "buy", size, CLOID))
    return created_at


def test_entry_that_lands_late_is_unknown_until_it_shows(client, hl, clock):
    hl.lose_order = True
    created_at = lose_entry(client, hl)
    for _ in range(2):
        with pytest.raises(ExchangeUnavailable):  # "unknownOid" now, but it may still arrive
            run(client.resolve_entry("SOL", CLOID, created_at, True))
        clock.advance(2)
    hl.land()
    result = run(client.resolve_entry("SOL", CLOID, created_at, True))
    assert result.success and result.executed_size == 2.0 and result.executed_price == 58.894
    assert result.fee == pytest.approx(2 * 58.894 * FEE)


def test_entry_that_never_arrived_is_settled_only_after_its_expiry(client, hl, clock):
    hl.lose_order = True
    created_at = lose_entry(client, hl)
    clock.advance(client_mod.ENTRY_EXPIRY_SEC + 1)
    with pytest.raises(ExchangeUnavailable):  # our clock may be fast
        run(client.resolve_entry("SOL", CLOID, created_at, True))
    clock.advance(client_mod.EXPIRY_MARGIN_SEC)
    assert run(client.resolve_entry("SOL", CLOID, created_at, True)) is None
    assert hl.land() == [{"status": "err", "response": "Action expired"}] and not hl.positions


@pytest.mark.parametrize("kind", ["orderStatus", "userFillsByTime"])
def test_unreadable_outcome_stays_unknown(client, hl, clock, kind):
    hl.lose_response = True
    created_at = lose_entry(client, hl)
    clock.advance(3600)
    hl.fail[kind] = ConnectionError("dns")
    with pytest.raises(ExchangeUnavailable):
        run(client.resolve_entry("SOL", CLOID, created_at, True))
    hl.fail = {}
    assert run(client.resolve_entry("SOL", CLOID, created_at, True)).executed_size == 2.0


def test_partly_filled_entry_waits_for_all_its_fills(client, hl):
    hl.trade("SOL", True, 7.0, 50.0)  # another order's fill is not ours
    original = hl.trade

    def in_two_fills(coin, is_buy, size, price, *ids):
        original(coin, is_buy, size / 2, price, *ids)
        original(coin, is_buy, size / 2, price + 1, *ids)

    hl.trade = in_two_fills
    hl.fill_ratio, hl.lose_response = 0.5, True
    created_at = lose_entry(client, hl)
    late = hl.fills.pop()
    with pytest.raises(ExchangeUnavailable):
        run(client.resolve_entry("SOL", CLOID, created_at, True))
    hl.fills.append(late)
    result = run(client.resolve_entry("SOL", CLOID, created_at, True))
    assert result.executed_size == 1.0 and result.executed_price == pytest.approx(59.394)


@pytest.mark.parametrize("status,settled", [("iocCancelRejected", True), ("open", False)])
def test_known_but_unfilled_entry(client, hl, status, settled):
    hl.fill_ratio, hl.lose_response = 0.0, True
    created_at = lose_entry(client, hl)
    hl.order_log[CLOID]["status"] = status
    if settled:  # conclusive at once
        assert run(client.resolve_entry("SOL", CLOID, created_at, True)) is None
    else:
        with pytest.raises(ExchangeUnavailable):
            run(client.resolve_entry("SOL", CLOID, created_at, True))


@pytest.mark.parametrize("fast", [0, 600, -600])
def test_entry_is_found_although_our_clock_is_wrong(client, hl, clock, fast):
    hl.lose_response, hl.skew = True, -fast
    if fast < 0:  # it would refuse our order as expired
        hl._deliver = lambda payload: hl._action(payload["action"])
    created_at = lose_entry(client, hl)
    result = run(client.resolve_entry("SOL", CLOID, created_at, True))
    assert result.executed_size == 2.0
    assert result.timestamp == pytest.approx(created_at - fast, abs=2)
    hl.order_log.clear()  # the exchange forgets old orders, but not their fills
    clock.advance(86400)
    assert run(client.resolve_entry("SOL", CLOID, created_at, True)).executed_size == 2.0


def test_fast_clock_keeps_an_entry_alive_longer(client, hl, clock):
    hl.lose_order, hl.skew = True, -600
    created_at = lose_entry(client, hl)
    clock.advance(300)
    with pytest.raises(ExchangeUnavailable):
        run(client.resolve_entry("SOL", CLOID, created_at, True))
    hl.land()
    assert hl.positions
    assert run(client.resolve_entry("SOL", CLOID, created_at, True)).executed_size == 2.0


def test_entry_with_a_position_but_no_order_or_fill_yet_stays_pending(client, hl, clock):
    hl.lose_response = True
    created_at = lose_entry(client, hl)
    fills, hl.fills = hl.fills, []
    hl.order_log.clear()
    clock.advance(3600)
    with pytest.raises(ExchangeUnavailable, match="position in its direction"):
        run(client.resolve_entry("SOL", CLOID, created_at, True))
    assert run(client.resolve_entry("SOL", CLOID, created_at, False)) is None  # not a short
    hl.fills = fills
    assert run(client.resolve_entry("SOL", CLOID, created_at, True)).executed_size == 2.0


def test_clock_offset_ignores_slow_answers(client, hl, clock):
    assert client.clock_offset is None
    for skew in (0, 40, -40):
        hl.skew = skew
        run(client.get_open_positions())
        assert client.clock_offset == pytest.approx(-skew, abs=1)
    hl.skew, original = 0.0, hl._info_clearinghouseState
    for before, after in ((14, 0), (0, 14)):
        hl._info_clearinghouseState = lambda *a: (
            clock.advance(before), original(*a), clock.advance(after))[1]
        run(client.get_open_positions())
        assert client.clock_offset == pytest.approx(0, abs=0.1)
    hl._info_clearinghouseState = lambda *a: {"assetPositions": []}
    assert run(client.get_open_positions()) == {} and client.clock_offset is None


def test_only_entries_expire(client, hl):
    before = time.time()
    assert run(client.place_market_order("ETH", "buy", 0.01, CLOID)).success
    run(client.place_trigger_order("ETH", "sell", 0.01, 1400.0))
    assert run(client.close_position("ETH")).success
    assert run(client.cancel_all_orders("ETH"))
    leverage, entry, *exits = [p["expiresAfter"] for p in hl.payloads]
    assert before + 14 < entry / 1000 < time.time() + 15.01
    assert leverage is None and exits == [None] * 3
    assert hl.sent("order")[0]["orders"][0]["c"] == CLOID


def test_slow_preparation_cannot_outlive_the_recorded_window(client, hl, clock):
    original = hl._info_allMids
    hl._info_allMids = lambda *a: clock.advance(20) or original(*a)
    assert not run(client.place_market_order("ETH", "buy", 0.01)).success
    assert not hl.positions


def test_before_send_has_the_last_word(client, hl):
    seen = []

    def veto():
        seen.extend(a["type"] for a in hl.actions)
        return "stopped"

    result = run(client.place_market_order("ETH", "buy", 0.01, CLOID, veto))
    assert not result.success and result.error_message == "stopped"
    assert seen == ["updateLeverage"] and not hl.sent("order")

    def broken():
        raise ValueError("boom")

    assert not run(client.place_market_order("ETH", "buy", 0.01, CLOID, broken)).success
    assert not hl.sent("order")
    assert run(client.place_market_order("ETH", "buy", 0.01, CLOID, lambda: None)).success


def test_nonces_are_unique_across_threads(client, hl, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    threads = [
        threading.Thread(target=lambda: [
            run(client.place_trigger_order("BTC", "sell", 0.01, 46000.0)) for _ in range(5)
        ])
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    nonces = [p["nonce"] for p in hl.payloads]
    assert len(nonces) == 20 == len(set(nonces))


def test_leverage_is_set_once_and_capped_by_the_coin(client, hl):
    for _ in range(2):
        assert run(client.place_market_order("ETH", "buy", 0.01)).success
    assert run(client.place_market_order("TINY", "buy", 20000)).success
    sent = [(a["asset"], a["leverage"], a["isCross"]) for a in hl.sent("updateLeverage")]
    assert sent == [(2, config.MAX_LEVERAGE, True), (4, 3, False)]


def test_leverage_failure_blocks_the_entry(client, hl):
    hl.script["updateLeverage"] = [{"status": "err", "response": "Cannot decrease leverage"}]
    result = run(client.place_market_order("ETH", "buy", 0.01))
    assert not result.success and "leverage" in result.error_message
    assert not hl.sent("order")
    assert run(client.place_market_order("ETH", "buy", 0.01)).success  # retried, not cached


@pytest.mark.parametrize("coin", ["GONE", "XRP"])
def test_untradeable_coin_is_refused(client, hl, coin):
    assert not run(client.place_market_order(coin, "buy", 100)).success
    assert not hl.sent("order")
    assert coin not in run(client.tradeable_coins())


@pytest.mark.parametrize("coin", ["BTC", "ETH", "SOL", "DOGE", "TINY"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_triggers_are_accepted_for_every_coin(client, hl, coin, side):
    size = client.format_size(50 / MIDS[coin], coin)
    result = run(client.place_trigger_order(coin, side, size, MIDS[coin] * 0.9712345))
    assert order_error(result) is None, result
    order = hl.orders[0]
    # The limit leaves room to fill through a gap.
    ratio = float(order["limitPx"]) / float(order["triggerPx"])
    assert ratio == pytest.approx(1.1 if side == "buy" else 0.9, rel=2e-3)


def test_order_error_looks_past_the_top_level_ok():
    assert order_error(ack({"error": "Invalid TP/SL price."})) == "Invalid TP/SL price."
    assert order_error({"status": "error", "error": "boom"})
    assert order_error(ack("waitingForTrigger")) is None


# -- closing ------------------------------------------------------------


def test_close_sends_one_order_and_looks_nothing_up_afterwards(client, hl):
    hl.trade("DOGE", False, 1000, 0.05)
    hl.fail["userFillsByTime"] = AssertionError("exits must not wait for this")
    result = run(client.close_position("DOGE"))
    assert result.success and result.executed_size == 1000 and result.executed_price == 0.049406
    order = hl.sent("order")[0]["orders"][0]
    assert order["r"] and float(order["p"]) == pytest.approx(0.049406 * 1.05, rel=1e-4)


def test_close_without_position(client):
    result = run(client.close_position("BTC"))
    assert result.already_flat and not result.success


def test_position_gone_between_the_read_and_the_close(client, hl):
    hl.trade("BTC", True, 0.01, 47000.0)
    hl.on_order = lambda action: hl.positions.clear()
    result = run(client.close_position("BTC"))
    assert not result.success and not result.already_flat and not hl.positions


def test_close_when_account_state_is_unknown(client, hl):
    hl.trade("BTC", True, 0.01, 47000.0)
    hl.fail["clearinghouseState"] = rate_limited()
    result = run(client.close_position("BTC"))
    assert not result.success and not result.already_flat


def test_market_data_backoff_does_not_block_account_calls(client, hl):
    hl.trade("BTC", True, 0.01, 47000.0)
    run(client.place_trigger_order("BTC", "sell", 0.01, 46000.0))
    hl.fail["allMids"] = [rate_limited()]
    with pytest.raises(RuntimeError):
        run(client.get_prices())
    assert run(client.get_prices()) == {}  # market data is backing off
    assert run(client.get_open_positions()) == {"BTC": {"szi": 0.01, "entry_px": 47000.0}}
    assert run(client.close_position("BTC")).success
    assert run(client.cancel_all_orders("BTC")) and not hl.orders


# -- account reads ------------------------------------------------------


@pytest.mark.parametrize("failure", [rate_limited(), ConnectionError("dns")])
def test_account_reads_raise_instead_of_guessing(client, hl, failure):
    for kind in ("clearinghouseState", "allMids", "userFillsByTime", "frontendOpenOrders"):
        hl.fail[kind] = failure
    for call in (
        client.get_open_positions(), client.get_equity(), client.get_exchange_prices(),
        client.get_closing_fills("BTC", 0), client.get_open_orders(),
    ):
        with pytest.raises(ExchangeUnavailable):
            run(call)


def test_malformed_account_state_is_unknown(client, hl):
    hl._info_clearinghouseState = lambda p, testnet: {"error": "Could not parse JSON: <html>"}
    with pytest.raises(ExchangeUnavailable):
        run(client.get_open_positions())
    with pytest.raises(ExchangeUnavailable):
        run(client.get_equity())


def test_funding_is_summed_per_coin_across_pages(client, hl):
    for hour in range(300):
        hl.pay_funding("BTC", -0.5, 1000 + hour * 3600)
        hl.pay_funding("ETH", 2.0, 1000 + hour * 3600)
    hl.pay_funding("BTC", 1.0, 1000 + 300 * 3600)
    end = (1000 + 300 * 3600) * 1000
    assert run(client.get_funding("BTC", 0, end)) == -149.0
    assert run(client.get_funding("BTC", 0, end - 1)) == -150.0
    assert run(client.get_funding("BTC", end - 3600_000, end)) == 0.5
    assert run(client.get_funding("SOL", 0, end)) == 0.0
    hl.fail["userFunding"] = rate_limited()
    with pytest.raises(ExchangeUnavailable):
        run(client.get_funding("BTC", 0, end))


def test_no_account_configured_is_unknown(hl):
    with pytest.raises(ExchangeUnavailable):
        run(HyperLiquidClient().get_open_positions())


def test_equity_standard_account(client):
    assert run(client.get_equity()) == (1000.0, 900.0)


def test_equity_unified_account_is_the_spot_total(client, hl):
    hl.abstraction = "unifiedAccount"
    hl.margin = {"accountValue": "0.0", "totalMarginUsed": "0.0"}
    hl.trade("BTC", True, 0.01, 40000.0)  # open PnL is already inside the total
    hl.spot = {
        "balances": [
            {"coin": "HYPE", "token": 1105, "total": "3", "hold": "0"},
            {"coin": "USDC", "token": 0, "total": "998.7", "hold": "16.5"},
        ],
        "tokenToAvailableAfterMaintenance": [[0, "990.0"]],
    }
    assert run(client.get_equity()) == (998.7, pytest.approx(982.2))


def test_equity_portfolio_margin_ignores_negative_hold(client, hl):
    hl.abstraction = "portfolioMargin"
    hl.spot = {"balances": [{"coin": "USDC", "token": 0, "total": "500", "hold": "-9000"}]}
    assert run(client.get_equity()) == (500.0, 500.0)


def test_equity_unknown_mode_is_unknown(client, hl):
    hl.abstraction = {"error": "nope"}
    with pytest.raises(ExchangeUnavailable):
        run(client.get_equity())


def test_exchange_prices_come_from_the_trading_network(client, hl):
    assert run(client.get_exchange_prices())["BTC"] == 47099.5
    assert run(client.get_prices())["BTC"] == 94199.0


def test_closing_fills_exclude_opens_other_coins_and_the_flipped_part(client, hl):
    hl.trade("ETH", True, 1.0, 1500.0)
    hl.trade("BTC", True, 0.01, 47000.0)
    hl.trade("BTC", False, 0.004, 47500.0)
    hl.trade("BTC", False, 0.010, 47600.0)  # closes 0.006, opens a 0.004 short
    fills = run(client.get_closing_fills("BTC", 0))
    assert [f["sz"] for f in fills] == pytest.approx([0.004, 0.006])
    assert fills[1]["fee"] == pytest.approx(0.006 * 47600 * FEE)
    assert fills[0]["closedPnl"] == pytest.approx(2.0)


# -- cancelling ---------------------------------------------------------


def test_cancel_reports_refused_cancels(client, hl):
    hl.trade("BTC", True, 0.01, 47000.0)
    run(client.place_trigger_order("BTC", "sell", 0.01, 46000.0))
    run(client.place_trigger_order("ETH", "sell", 0.01, 1400.0))
    hl.script["cancel"] = [ack({"error": "Too many requests"}), {"status": "err", "response": "x"}]
    assert not run(client.cancel_all_orders("BTC"))
    assert not run(client.cancel_all_orders("BTC"))
    assert run(client.cancel_all_orders("BTC"))
    assert [o["coin"] for o in hl.orders] == ["ETH"]
    hl.script["cancel"] = [ack({"error": "Order was never placed, already canceled, or filled."})]
    assert run(client.cancel_all_orders("ETH"))


# -- startup ------------------------------------------------------------


def test_client_recovers_after_starting_offline(hl, monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)
    down = ConnectionError("dns")
    hl.fail = {k: down for k in ("spotMeta", "meta", "allMids", "clearinghouseState", "candleSnapshot")}
    client = HyperLiquidClient(private_key="0x" + "11" * 32)
    with pytest.raises(ExchangeUnavailable):
        run(client.tradeable_coins())
    hl.fail = {}
    hl._info_candleSnapshot = lambda p, testnet: [p["req"]["coin"]]
    assert client.info.candles_snapshot("BTC", "1h", 0, 1) == ["BTC"]
    assert run(client.place_market_order("BTC", "buy", 0.001)).success
    assert run(client.close_position("BTC")).success


def test_requests_have_a_timeout(client):
    for api in (client.info, client.account_info, client.exchange):
        assert api.timeout
