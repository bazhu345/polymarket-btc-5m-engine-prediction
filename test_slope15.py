"""SLOPE15：0交叉斜率单次 taker 单元测试。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_slope15", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, ok, price, shares, notional, fee, oid):
        self.ok = ok; self.price = price; self.shares = shares
        self.notional = notional; self.fee = fee; self.order_id = oid
        self.status = "filled" if ok else "reject"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []
        self._oid = 7000

    def update_books(self, books): pass

    def buy_taker(self, token, side, price, shares, slippage, reason):
        price = float(price); shares = float(shares)
        self.takes.append((side, price, shares, reason))
        self._oid += 1
        return _Fill(True, price, shares, price * shares, 0.0, self._oid)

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
                 "DRYX_REV50_ENABLED", "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED", "LATE_ENTRY_ENABLED",
                 "ENTRY_STOP_ENABLED", "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MIN_SECONDS = 999.0
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_SLOPE15_ENABLED = 1
    config.DRYX_SLOPE15_START = 1.5
    config.DRYX_SLOPE15_USD = 1.0
    config.DRYX_SLOPE15_STOP_ASK = 0.95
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
    return [t for t in ex.takes if t[3] == "dryx_slope15"]


def take_events(events):
    return [e for e in events if e.get("event") == "dryx_slope15_take"]


def reset_up_segment(eng):
    """令下一拍 Up 分段均线等于当拍 mid，便于精确构造斜率档位。"""
    eng.state.ma_seg_up_sum = 0.0
    eng.state.ma_seg_up_n = 0


def init_up(eng):
    tick(eng, 0, (0.49, 0.51), (0.39, 0.41))  # ma_init_up=0.50


def test_threshold_and_single_take():
    """1.5恰好不触发；>1.5只买一次，之后斜率继续上升也不再加购。"""
    eng, ex, events = new_engine()
    init_up(eng)
    reset_up_segment(eng)
    tick(eng, 60, (0.74, 0.76), (0.29, 0.31))  # slope=1.50，严格大于才触发
    assert takes(ex) == []

    reset_up_segment(eng)
    tick(eng, 61, (0.75, 0.77), (0.29, 0.31))  # slope=1.52 → 唯一一笔
    assert len(takes(ex)) == 1

    reset_up_segment(eng)
    tick(eng, 62, (0.85, 0.87), (0.29, 0.31))  # slope=1.72，不再加购
    tick(eng, 63, (0.85, 0.87), (0.29, 0.31))
    tick(eng, 64, (0.85, 0.87), (0.29, 0.31))
    assert len(takes(ex)) == 1

    ev = take_events(events)
    assert [e["threshold"] for e in ev] == [1.5]
    assert [e["elapsed_s"] for e in ev] == [61]
    assert all(t[0] == "Up" for t in takes(ex))
    assert eng.state.slope15_seq == 1
    print("PASS test_threshold_and_single_take")


def test_high_ask_permanently_stops():
    """有效斜率期lead ask≥0.95后永久停止；ask回落也不再买。"""
    eng, ex, events = new_engine()
    init_up(eng)
    reset_up_segment(eng)
    tick(eng, 60, (0.94, 0.96), (0.29, 0.31))  # slope=1.90，ask=0.96 → 停止
    assert eng.state.slope15_stopped is True and takes(ex) == []
    reset_up_segment(eng)
    tick(eng, 61, (0.85, 0.87), (0.29, 0.31))
    tick(eng, 62, (0.85, 0.87), (0.29, 0.31))
    assert takes(ex) == []
    stops = [e for e in events if e.get("event") == "dryx_slope15_stop"]
    assert len(stops) == 1 and stops[0]["ask"] == 0.96
    print("PASS test_high_ask_permanently_stops")


def test_crosses_must_be_zero():
    """已有交叉时，即使斜率超过门槛也不触发。"""
    eng, ex, events = new_engine()
    init_up(eng)
    tick(eng, 1, (0.39, 0.41), (0.59, 0.61))  # Down上穿，crosses=1
    tick(eng, 61, (0.39, 0.41), (0.75, 0.77))  # 满60s且Down slope>1.5
    assert eng.state.crosses == 1 and eng.state.ma_slope_latest["slope"] > 1.5
    assert takes(ex) == []
    print("PASS test_crosses_must_be_zero")


def test_enabled_switch():
    """独立开关关闭时不触发，也不写停止事件。"""
    eng, ex, events = new_engine()
    config.DRYX_SLOPE15_ENABLED = 0
    init_up(eng)
    reset_up_segment(eng)
    tick(eng, 60, (0.94, 0.96), (0.29, 0.31))
    assert takes(ex) == [] and eng.state.slope15_stopped is False
    assert not [e for e in events if str(e.get("event", "")).startswith("dryx_slope15")]
    print("PASS test_enabled_switch")


def main():
    test_threshold_and_single_take()
    test_high_ask_permanently_stops()
    test_crosses_must_be_zero()
    test_enabled_switch()
    E.time.time = _orig_time
    print("\nALL SLOPE15 TESTS PASSED")


if __name__ == "__main__":
    main()
