"""SLOPE145：有效实时斜率>=1.45时，当前lead单次taker $1。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_slope145", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, price, shares, oid):
        self.ok = True; self.price = price; self.shares = shares
        self.notional = price * shares; self.fee = 0.0; self.order_id = oid
        self.status = "filled"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []
        self._oid = 9500

    def update_books(self, books): pass

    def buy_taker(self, token, side, price, shares, slippage, reason):
        price = float(price); shares = float(shares)
        self.takes.append((side, price, shares, reason))
        self._oid += 1
        return _Fill(price, shares, self._oid)

    def place_maker(self, token, side, price, shares, reason, slug, end_ts):
        self._oid += 1
        return type("O", (), {"order_id": self._oid})()

    def pending(self): return []
    def cancel(self, order, reason): pass
    def poll_makers(self): return []


class Feed:
    def __init__(self, market, books):
        self.market = market
        self.books = books


_orig_time = E.time.time


class _DummyRisk:
    tripped = False

    def __init__(self): self.today_cost = 0.0
    def record(self, add): self.today_cost += add
    def roll(self): pass
    def status(self):
        return {"date": "", "today_pnl": 0.0, "limit_usd": 0.0,
                "trades": 0, "tripped": False}
    def _load(self): return {}
    def _save(self): pass


def _patch_cfg():
    E.runtime_params.refresh = lambda: None
    E.runtime_params.ensure = lambda: None
    E.DryXRiskGuard = _DummyRisk
    for name in ("DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED",
                 "DRYX_MANY_CROSS_ENABLED", "DRYX_CROSS9_ENABLED",
                 "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED",
                 "DRYX_BREAK05_HEDGE_ENABLED", "DRYX_MA_BREAK_ENABLED",
                 "DRYX_RECOUP_ENABLED", "DRYX_LATE60_ENABLED",
                 "DRYX_REV50_ENABLED", "DRYX_SLOPE15_ENABLED",
                 "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED",
                 "LATE_ENTRY_ENABLED", "ENTRY_STOP_ENABLED",
                 "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MIN_SECONDS = 999.0
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_SLOPE145_ENABLED = 1
    config.DRYX_SLOPE145_START = 1.45
    config.DRYX_SLOPE145_USD = 1.0
    config.DRYX_SPREAD_MAX = 0.0
    config.DRYX_DEPTH_MIN = 0.0
    config.TAKER_FEE_RATE = 0.0


def new_engine():
    _patch_cfg()
    E.time.time = _orig_time
    ex = FakeExec()
    eng = E.DryXEngine(executor=ex)
    events = []
    eng._write = lambda rec: events.append(rec)
    return eng, ex, events


def tick(eng, elapsed, up, dn):
    E.time.time = lambda: START + elapsed
    ts = START + elapsed
    books = {
        TOK_U: {"bid": up[0], "ask": up[1], "ts": ts, "ask_sz": 100},
        TOK_D: {"bid": dn[0], "ask": dn[1], "ts": ts, "ask_sz": 100},
    }
    eng.on_tick(Feed(MARKET, books))


def takes(ex):
    return [t for t in ex.takes if t[3] == "dryx_slope145"]


def test_threshold_is_inclusive_and_single():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.39, 0.41), (0.19, 0.21))   # ma_init_up=.40
    tick(eng, 60, (0.75, 0.77), (0.19, 0.21))  # seg_ma=.58，slope=1.45
    assert abs(eng.state.ma_slope_latest["slope"] - 1.45) < 1e-9
    ts = takes(ex)
    assert len(ts) == 1 and ts[0][0] == "Up" and ts[0][1] == 0.77
    assert abs(ts[0][2] - 1.30) < 1e-9 and eng.state.slope145_done is True
    tick(eng, 61, (0.76, 0.78), (0.19, 0.21))
    assert len(takes(ex)) == 1
    ev = [e for e in events if e.get("event") == "dryx_slope145_take"]
    assert len(ev) == 1 and ev[0]["slope"] == 1.45 and ev[0]["crosses"] == 0
    print("PASS test_threshold_is_inclusive_and_single")


def test_before_60_no_trigger():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.39, 0.41), (0.19, 0.21))
    tick(eng, 59, (0.75, 0.77), (0.19, 0.21))
    assert eng.state.ma_slope_latest is None and takes(ex) == []
    print("PASS test_before_60_no_trigger")


def test_below_threshold_no_trigger():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.39, 0.41), (0.19, 0.21))
    tick(eng, 60, (0.74, 0.76), (0.19, 0.21))  # slope=1.4375
    assert eng.state.ma_slope_latest["slope"] < 1.45 and takes(ex) == []
    print("PASS test_below_threshold_no_trigger")


def test_crosses_allowed_and_current_lead_used():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.39, 0.41), (0.29, 0.31))  # Up明确领先，建立prev_sign
    tick(eng, 10, (0.19, 0.21), (0.59, 0.61))  # cross 1，Down lead
    tick(eng, 70, (0.19, 0.21), (0.75, 0.77))  # Down slope>1.45
    ts = takes(ex)
    assert eng.state.crosses == 1 and len(ts) == 1 and ts[0][0] == "Down"
    ev = [e for e in events if e.get("event") == "dryx_slope145_take"]
    assert len(ev) == 1 and ev[0]["crosses"] == 1 and ev[0]["side"] == "Down"
    print("PASS test_crosses_allowed_and_current_lead_used")


def test_enabled_switch():
    eng, ex, events = new_engine()
    config.DRYX_SLOPE145_ENABLED = 0
    tick(eng, 0, (0.39, 0.41), (0.19, 0.21))
    tick(eng, 60, (0.75, 0.77), (0.19, 0.21))
    assert takes(ex) == [] and eng.state.slope145_done is False
    assert not [e for e in events if str(e.get("event", "")).startswith("dryx_slope145")]
    print("PASS test_enabled_switch")


def main():
    test_threshold_is_inclusive_and_single()
    test_before_60_no_trigger()
    test_below_threshold_no_trigger()
    test_crosses_allowed_and_current_lead_used()
    test_enabled_switch()
    E.time.time = _orig_time
    print("\nALL SLOPE145 TESTS PASSED")


if __name__ == "__main__":
    main()
