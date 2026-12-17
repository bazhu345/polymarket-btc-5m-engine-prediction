"""SLOPEX：交叉后动态等待 + 斜率单次 taker 单元测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_slopex", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, price, shares, oid):
        self.ok = True; self.price = price; self.shares = shares
        self.notional = price * shares; self.fee = 0.0; self.order_id = oid
        self.status = "filled"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []
        self._oid = 8000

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
                 "DRYX_REV50_ENABLED", "DRYX_SLOPE15_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED",
                 "LATE_ENTRY_ENABLED", "ENTRY_STOP_ENABLED",
                 "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MIN_SECONDS = 999.0
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_SLOPEX_ENABLED = 1
    config.DRYX_SLOPEX_START = 1.0
    config.DRYX_SLOPEX_USD = 1.0
    config.DRYX_SLOPEX_CROSS_DELAY = 10.0
    config.DRYX_SLOPEX_STOP_ASK = 0.90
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
    return [t for t in ex.takes if t[3] == "dryx_slopex"]


def take_events(events):
    return [e for e in events if e.get("event") == "dryx_slopex_take"]


def init_up(eng):
    tick(eng, 0, (0.49, 0.51), (0.39, 0.41))  # Up mid=.50 / Down mid=.40


def reset_dn_segment(eng):
    eng.state.ma_seg_dn_sum = 0.0
    eng.state.ma_seg_dn_n = 0


def reset_up_segment(eng):
    eng.state.ma_seg_up_sum = 0.0
    eng.state.ma_seg_up_n = 0


def test_cross1_wait70_single_take():
    """第1交叉后60s有斜率但不买，70s只买一次，之后斜率上升不再加购。"""
    eng, ex, events = new_engine()
    init_up(eng)
    tick(eng, 10, (0.39, 0.41), (0.59, 0.61))  # cross 1 @10，Down lead
    tick(eng, 70, (0.39, 0.41), (0.59, 0.61))  # 满60s slope=1.5，但未满70s
    assert eng.state.ma_slope_latest["slope"] > 1.0 and takes(ex) == []

    reset_dn_segment(eng)
    tick(eng, 80, (0.29, 0.31), (0.394, 0.414))  # 满70s，slope=1.01 → 唯一一笔
    assert len(takes(ex)) == 1
    reset_dn_segment(eng)
    tick(eng, 81, (0.29, 0.31), (0.47, 0.49))    # slope=1.20，不再加购
    tick(eng, 82, (0.29, 0.31), (0.47, 0.49))
    tick(eng, 83, (0.29, 0.31), (0.47, 0.49))
    assert len(takes(ex)) == 1
    ev = take_events(events)
    assert [e["threshold"] for e in ev] == [1.0]
    assert [e["elapsed_s"] for e in ev] == [80]
    assert ev[0]["crosses"] == 1 and ev[0]["wait_s"] == 70
    assert all(t[0] == "Down" for t in takes(ex))
    assert eng.state.slopex_seq == 1
    print("PASS test_cross1_wait70_single_take")


def test_stop_rearms_on_cross2_wait80():
    """当前段ask≥0.9停止；第2交叉重新武装，并按80s等待、首档1.0重新开始。"""
    eng, ex, events = new_engine()
    init_up(eng)
    tick(eng, 10, (0.39, 0.41), (0.59, 0.61))  # cross 1
    tick(eng, 70, (0.29, 0.31), (0.90, 0.91))  # 斜率已产生，ask=.91 → 当前段停止
    assert eng.state.slopex_stopped is True and takes(ex) == []

    tick(eng, 90, (0.59, 0.61), (0.39, 0.41))  # cross 2，Up lead，状态重置
    assert eng.state.crosses == 2 and eng.state.slopex_stopped is False
    assert eng.state.slopex_seq == 0
    tick(eng, 160, (0.59, 0.61), (0.39, 0.41))  # 满60s，但未满60+2*10=80s
    assert eng.state.ma_slope_latest["slope"] > 1.0 and takes(ex) == []
    tick(eng, 170, (0.59, 0.61), (0.39, 0.41))  # 满80s → 新段首档
    ev = take_events(events)
    assert len(ev) == 1 and ev[0]["elapsed_s"] == 170
    assert ev[0]["crosses"] == 2 and ev[0]["wait_s"] == 80
    assert ev[0]["threshold"] == 1.0 and ev[0]["side"] == "Up"
    print("PASS test_stop_rearms_on_cross2_wait80")


def test_below_one_buys_lag_and_equal_skips():
    """slope=1.0不买；slope<1.0按实际落后方ask买$1一次，方向与lead相反。"""
    eng, ex, events = new_engine()
    init_up(eng)
    tick(eng, 10, (0.39, 0.41), (0.59, 0.61))  # cross 1，Down lead
    tick(eng, 70, (0.39, 0.41), (0.59, 0.61))  # 斜率已产生但未满70s
    assert takes(ex) == []

    reset_dn_segment(eng)
    tick(eng, 80, (0.29, 0.31), (0.39, 0.41))  # 满70s，Down slope=1.00 → 不买
    assert eng.state.ma_slope_latest["slope"] == 1.0 and takes(ex) == []

    reset_dn_segment(eng)
    tick(eng, 81, (0.09, 0.11), (0.19, 0.21))  # Down slope=.50 → taker落后方Up@.11
    tick(eng, 82, (0.09, 0.11), (0.19, 0.21))  # 当前段已完成，不重复
    ts = takes(ex)
    assert len(ts) == 1 and ts[0][0] == "Up" and ts[0][1] == 0.11
    ev = take_events(events)
    assert len(ev) == 1 and ev[0]["elapsed_s"] == 81
    assert ev[0]["side"] == "Up" and ev[0]["direction"] == "lag"
    assert ev[0]["slope"] == 0.5 and ev[0]["threshold"] == 1.0
    assert eng.state.ma_slope_latest["side"] == "down" and eng.state.slopex_seq == 1
    print("PASS test_below_one_buys_lag_and_equal_skips")


def test_no_cross_no_trigger():
    """0交叉即使斜率>1也不走SLOPEX。"""
    eng, ex, events = new_engine()
    init_up(eng)
    reset_up_segment(eng)
    tick(eng, 60, (0.75, 0.77), (0.29, 0.31))
    assert eng.state.crosses == 0 and eng.state.ma_slope_latest["slope"] > 1.0
    assert takes(ex) == []
    print("PASS test_no_cross_no_trigger")


def test_enabled_switch():
    eng, ex, events = new_engine()
    config.DRYX_SLOPEX_ENABLED = 0
    init_up(eng)
    tick(eng, 10, (0.39, 0.41), (0.59, 0.61))
    tick(eng, 80, (0.39, 0.41), (0.59, 0.61))
    assert takes(ex) == []
    assert not [e for e in events if str(e.get("event", "")).startswith("dryx_slopex")]
    print("PASS test_enabled_switch")


def main():
    test_cross1_wait70_single_take()
    test_below_one_buys_lag_and_equal_skips()
    test_stop_rearms_on_cross2_wait80()
    test_no_cross_no_trigger()
    test_enabled_switch()
    E.time.time = _orig_time
    print("\nALL SLOPEX TESTS PASSED")


if __name__ == "__main__":
    main()
