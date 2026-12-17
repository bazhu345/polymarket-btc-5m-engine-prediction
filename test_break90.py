"""BREAK90：0交叉、90s后 lead ask破前高且斜率>1.1 的单次 taker 测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_break90", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, price, shares, oid):
        self.ok = True; self.price = price; self.shares = shares
        self.notional = price * shares; self.fee = 0.0; self.order_id = oid
        self.status = "filled"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []
        self._oid = 9000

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
                 "DRYX_SLOPEX_ENABLED", "LATE_ENTRY_ENABLED",
                 "ENTRY_STOP_ENABLED", "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MIN_SECONDS = 999.0
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_BREAK90_ENABLED = 1
    config.DRYX_BREAK90_AFTER = 90.0
    config.DRYX_BREAK90_SLOPE = 1.1
    config.DRYX_BREAK90_USD = 2.0
    config.DRYX_SLOPE145_ENABLED = 0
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
    return [t for t in ex.takes if t[3] == "dryx_break90"]


def prepare_up_high(eng):
    tick(eng, 0, (0.49, 0.51), (0.39, 0.41))   # ma_init_up=.50
    tick(eng, 50, (0.79, 0.80), (0.29, 0.31))  # 前高ask=.80


def test_breakout_after_90_single_take():
    eng, ex, events = new_engine()
    prepare_up_high(eng)
    tick(eng, 90, (0.81, 0.82), (0.29, 0.31))  # ask .82>.80，slope>1.1
    ts = takes(ex)
    assert len(ts) == 1 and ts[0][0] == "Up" and ts[0][1] == 0.82
    assert abs(ts[0][2] - 2.44) < 1e-9 and eng.state.break90_done is True
    tick(eng, 91, (0.82, 0.83), (0.29, 0.31))  # 再破高也不重复
    assert len(takes(ex)) == 1
    ev = [e for e in events if e.get("event") == "dryx_break90_take"]
    assert len(ev) == 1 and ev[0]["prev_ask_high"] == 0.80
    assert ev[0]["elapsed_s"] == 90 and ev[0]["slope"] > 1.1
    print("PASS test_breakout_after_90_single_take")


def test_before_90_no_trigger():
    eng, ex, events = new_engine()
    prepare_up_high(eng)
    tick(eng, 89, (0.81, 0.82), (0.29, 0.31))
    assert takes(ex) == [] and eng.state.break90_done is False
    print("PASS test_before_90_no_trigger")


def test_no_new_high_no_trigger():
    eng, ex, events = new_engine()
    prepare_up_high(eng)
    tick(eng, 90, (0.79, 0.80), (0.29, 0.31))  # 等于前高，不是突破
    assert eng.state.ma_slope_latest["slope"] > 1.1 and takes(ex) == []
    print("PASS test_no_new_high_no_trigger")


def test_slope_must_exceed_1_1():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.79, 0.80), (0.39, 0.41))   # ma_init_up=.795
    tick(eng, 50, (0.79, 0.80), (0.29, 0.31))
    tick(eng, 90, (0.81, 0.82), (0.29, 0.31))  # 破前高，但slope≈1.008
    assert eng.state.ma_slope_latest["slope"] < 1.1 and takes(ex) == []
    print("PASS test_slope_must_exceed_1_1")


def test_crosses_must_be_zero():
    eng, ex, events = new_engine()
    tick(eng, 0, (0.49, 0.51), (0.39, 0.41))
    tick(eng, 10, (0.39, 0.41), (0.59, 0.61))  # cross 1，Down lead
    tick(eng, 50, (0.29, 0.31), (0.79, 0.80))
    tick(eng, 90, (0.29, 0.31), (0.81, 0.82))
    assert eng.state.crosses == 1 and eng.state.ma_slope_latest["slope"] > 1.1
    assert takes(ex) == []
    print("PASS test_crosses_must_be_zero")


def test_enabled_switch():
    eng, ex, events = new_engine()
    config.DRYX_BREAK90_ENABLED = 0
    prepare_up_high(eng)
    tick(eng, 90, (0.81, 0.82), (0.29, 0.31))
    assert takes(ex) == [] and eng.state.break90_done is False
    assert not [e for e in events if str(e.get("event", "")).startswith("dryx_break90")]
    print("PASS test_enabled_switch")


def main():
    test_breakout_after_90_single_take()
    test_before_90_no_trigger()
    test_no_new_high_no_trigger()
    test_slope_must_exceed_1_1()
    test_crosses_must_be_zero()
    test_enabled_switch()
    E.time.time = _orig_time
    print("\nALL BREAK90 TESTS PASSED")


if __name__ == "__main__":
    main()
