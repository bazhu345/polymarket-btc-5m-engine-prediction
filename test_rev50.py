"""REV50 策略单元测试：230s 后原 lead 跌破 0.5，反转 taker + 固定价对冲。

运行：python test_rev50.py
所有实盘文件、风控与行情时间均隔离。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_rev50", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, ok, price, shares, notional, fee, oid):
        self.ok = ok; self.price = price; self.shares = shares
        self.notional = notional; self.fee = fee; self.order_id = oid
        self.status = "filled" if ok else "reject"; self.error = ""


class _Order:
    def __init__(self, oid, side, price, shares, reason):
        self.order_id = oid; self.side = side; self.price = price
        self.shares = shares; self.reason = reason


class FakeExec:
    def __init__(self):
        self.takes = []
        self.makers = []
        self.cancelled = []
        self._oid = 6000
        self._pending = {}

    def update_books(self, books): pass

    def buy_taker(self, token, side, price, shares, slippage, reason):
        price = float(price); shares = float(shares)
        self.takes.append((side, price, shares, reason))
        notional = price * shares
        fee = shares * config.TAKER_FEE_RATE * price * (1 - price)
        self._oid += 1
        return _Fill(True, price, shares, notional, fee, self._oid)

    def place_maker(self, token, side, price, shares, reason, slug, end_ts):
        self._oid += 1
        order = _Order(self._oid, side, float(price), float(shares), reason)
        self.makers.append(order)
        self._pending[order.order_id] = order
        return order

    def pending(self):
        return list(self._pending.values())

    def cancel(self, order, reason):
        self._pending.pop(order.order_id, None)
        self.cancelled.append(reason)

    def poll_makers(self):
        return []


class Feed:
    def __init__(self, market, books):
        self.market = market
        self.books = books


_orig_time = E.time.time


class _DummyRisk:
    tripped = False
    today_cost = 0.0

    def __init__(self):
        self.today_cost = 0.0

    def record(self, add):
        self.today_cost += add

    def roll(self): pass

    def status(self):
        return {"date": "", "today_pnl": 0.0, "limit_usd": 0.0,
                "trades": 0, "tripped": False}

    def _load(self): return {}

    def _save(self): pass


def _patch_cfg():
    """只保留 REV50，关闭其它下单策略及价差/深度过滤。"""
    E.runtime_params.refresh = lambda: None
    E.runtime_params.ensure = lambda: None
    E.DryXRiskGuard = _DummyRisk
    for name in ("DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED",
                 "DRYX_MANY_CROSS_ENABLED", "DRYX_CROSS9_ENABLED",
                 "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED",
                 "DRYX_BREAK05_HEDGE_ENABLED", "DRYX_MA_BREAK_ENABLED",
                 "DRYX_RECOUP_ENABLED", "DRYX_LATE60_ENABLED", "DRYX_SLOPE15_ENABLED",
                 "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED",
                 "LATE_ENTRY_ENABLED", "ENTRY_STOP_ENABLED",
                 "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MIN_SECONDS = 999.0  # 关闭基础 lead 建仓，避免污染 REV50 断言
    config.DRYX_REV50_ENABLED = 1
    config.DRYX_REV50_AFTER = 230.0
    config.DRYX_REV50_MAX_CROSS = 1
    config.DRYX_REV50_DIP_ASK = 0.50
    config.DRYX_REV50_SHARES = 5.0
    config.DRYX_REV50_HEDGE_PRICE = 0.05
    config.DRYX_REV50_HEDGE_SHARES = 10.0
    config.DRYX_REV50_HEDGE_MAX_PRICE = 0.80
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


def rev50_takes(ex):
    return [t for t in ex.takes if t[3] == "dryx_rev50"]


def rev50_hedges(ex):
    return [m for m in ex.makers if m.reason == "dryx_rev50_hedge"]


def test_basic_trigger_with_fixed_hedge():
    """230s 后 Up 原 lead 跌破 0.5 并反转 → taker Down 5 份，固定 Up@0.05 对冲。"""
    eng, ex, events = new_engine()
    tick(eng, 0, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 230, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 231, (0.47, 0.49), (0.50, 0.52))

    takes = rev50_takes(ex)
    assert len(takes) == 1, f"应触发 1 笔 REV50，实际 {takes}"
    side, price, shares, _ = takes[0]
    assert side == "Down" and abs(price - 0.52) < 1e-9 and abs(shares - 5.0) < 1e-9
    assert eng.state.crosses == 1 and eng.state.rev50_lead_side == "up"
    assert eng.state.rev50_done and abs(eng.state.rev50_price - 0.52) < 1e-9

    hedges = rev50_hedges(ex)
    assert len(hedges) == 1, f"应挂 1 笔固定对冲，实际 {hedges}"
    hedge = hedges[0]
    # 0.05×10=$0.50 低于最小名义 $1，按交易所规则放大为 20 份。
    assert hedge.side == "Up" and abs(hedge.price - 0.05) < 1e-9
    assert abs(hedge.shares - 20.0) < 1e-9
    assert eng.state.rev50_hedge_id == hedge.order_id
    assert eng.state.rev50_pending_hedge is False
    assert any(e["event"] == "dryx_rev50_take" for e in events)
    assert any(e["event"] == "dryx_rev50_hedge_placed" for e in events)

    tick(eng, 232, (0.47, 0.49), (0.50, 0.52))
    assert len(rev50_takes(ex)) == 1 and len(rev50_hedges(ex)) == 1, "一场只能触发一次"
    print("PASS test_basic_trigger_with_fixed_hedge")


def test_no_hedge_when_taker_price_high():
    """原 lead 跌破且反转，taker 成交价 0.82>=0.8 → 不挂对冲。"""
    eng, ex, _ = new_engine()
    tick(eng, 0, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 230, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 231, (0.17, 0.19), (0.80, 0.82))

    takes = rev50_takes(ex)
    assert len(takes) == 1 and takes[0][0] == "Down" and abs(takes[0][1] - 0.82) < 1e-9
    assert eng.state.rev50_done and eng.state.rev50_pending_hedge is False
    assert rev50_hedges(ex) == []
    print("PASS test_no_hedge_when_taker_price_high")


def test_more_than_one_cross_no_trigger():
    """230s 后的反转令交叉次数超过 1 → 不触发。"""
    eng, ex, _ = new_engine()
    tick(eng, 0, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 100, (0.39, 0.41), (0.59, 0.61))  # cross 1
    tick(eng, 150, (0.59, 0.61), (0.39, 0.41))  # cross 2
    tick(eng, 230, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 231, (0.47, 0.49), (0.50, 0.52))  # cross 3
    assert eng.state.crosses == 3
    assert rev50_takes(ex) == [] and rev50_hedges(ex) == []
    print("PASS test_more_than_one_cross_no_trigger")


def test_before_230_no_trigger():
    """反转跌破发生在 230s 前，不触发，也不延迟补触发。"""
    eng, ex, _ = new_engine()
    tick(eng, 0, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 229, (0.47, 0.49), (0.50, 0.52))
    tick(eng, 230, (0.47, 0.49), (0.50, 0.52))
    tick(eng, 231, (0.47, 0.49), (0.50, 0.52))
    assert rev50_takes(ex) == [] and rev50_hedges(ex) == []
    print("PASS test_before_230_no_trigger")


def test_original_lead_ask_not_below_half_no_trigger():
    """已反转，但原 lead ask=0.51，未跌破 0.5 → 不触发。"""
    eng, ex, _ = new_engine()
    tick(eng, 0, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 230, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 231, (0.49, 0.51), (0.51, 0.53))
    assert eng.state.crosses == 1
    assert rev50_takes(ex) == [] and rev50_hedges(ex) == []
    print("PASS test_original_lead_ask_not_below_half_no_trigger")


def main():
    test_basic_trigger_with_fixed_hedge()
    test_no_hedge_when_taker_price_high()
    test_more_than_one_cross_no_trigger()
    test_before_230_no_trigger()
    test_original_lead_ask_not_below_half_no_trigger()
    E.time.time = _orig_time
    print("\nALL REV50 TESTS PASSED")


if __name__ == "__main__":
    main()
