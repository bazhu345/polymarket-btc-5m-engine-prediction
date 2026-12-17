"""RECOUP 策略单元测试：60s 无交叉 + 开盘强 edge + lead ask 跌破分段均线后回到上方 → taker。

验证口径变更：下单量从「按 $1 名义换算份数」改为「固定 DRYX_RECOUP_SHARES（默认 5）份」，
但仍保留交易所最小单约束（max(min_taker_shares, SHARES)）。

运行：python test_recoup.py
依赖：与 engine.py 同目录，直接 import。monkeypatch engine.time.time 控制 elapsed。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

# ---------- 常量 ----------
START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_recoup", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


# ---------- Mock ----------
class _Fill:
    def __init__(self, ok, price, shares, notional, fee, oid):
        self.ok = ok; self.price = price; self.shares = shares
        self.notional = notional; self.fee = fee; self.order_id = oid
        self.status = "filled" if ok else "reject"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []          # list[(side, price, shares, reason)]
        self._oid = 5000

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
        return type("O", (), {"order_id": self._oid})()

    def pending(self):
        return []

    def cancel(self, order, reason): pass

    def poll_makers(self):
        return []


class Feed:
    def __init__(self, market, books):
        self.market = market
        self.books = books


# ---------- 测试工具 ----------
_orig_time = E.time.time


class _DummyRisk:
    tripped = False
    today_cost = 0.0

    def record(self, add):
        self.today_cost += add

    def roll(self): pass

    def status(self):
        return {"date": "", "today_pnl": 0.0, "limit_usd": 0.0,
                "trades": 0, "tripped": False}

    def _load(self): return {}

    def _save(self): pass


def _patch_cfg():
    """只保留 RECOUP，关掉其它策略与价差/深度过滤，避免干扰断言。"""
    E.runtime_params.refresh = lambda: None
    E.runtime_params.ensure = lambda: None
    E.DryXRiskGuard = _DummyRisk
    for name in ("DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED",
                 "DRYX_MANY_CROSS_ENABLED", "DRYX_CROSS9_ENABLED",
                 "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED",
                 "DRYX_BREAK05_HEDGE_ENABLED", "DRYX_MA_BREAK_ENABLED",
                 "DRYX_LATE60_ENABLED", "DRYX_REV50_ENABLED", "DRYX_SLOPE15_ENABLED",
                 "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED", "LATE_ENTRY_ENABLED",
                 "ENTRY_STOP_ENABLED", "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_RECOUP_ENABLED = 1
    config.DRYX_RECOUP_EDGE = 0.2
    config.DRYX_RECOUP_SECONDS = 60.0
    config.DRYX_RECOUP_SHARES = 5.0
    config.DRYX_RECOUP_SLOPE = 1.0
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_SPREAD_MAX = 0.0
    config.DRYX_DEPTH_MIN = 0.0
    config.TAKER_FEE_RATE = 0.0   # 费率归零，成交价=ask，断言干净


def new_engine():
    _patch_cfg()
    E.time.time = _orig_time
    ex = FakeExec()
    eng = E.DryXEngine(executor=ex)
    eng._write = lambda rec: None
    return eng, ex


def tick(eng, elapsed, up, dn):
    """推一拍。up/dn = (bid, ask)。控制 time.time = START + elapsed。"""
    E.time.time = lambda: START + elapsed
    t = START + elapsed
    books = {
        TOK_U: {"bid": up[0], "ask": up[1], "ts": t, "ask_sz": 100},
        TOK_D: {"bid": dn[0], "ask": dn[1], "ts": t, "ask_sz": 100},
    }
    eng.on_tick(Feed(MARKET, books))


def recoup_takes(ex):
    return [t for t in ex.takes if t[3] == "dryx_recoup"]


# ---------- 场景 ----------
def test_recoup_trigger_5_shares():
    """Up 领先 edge=0.20 武装；60s 无交叉；up_ask 先跌破分段均线再回到上方 → 触发，份数=5。"""
    eng, ex = new_engine()
    # 首拍 mid=.70（edge=.20）；此后 mid=.75，确保回归时 seg_ma/ma_init>1，仍买 lead。
    tick(eng, 0, (0.69, 0.71), (0.29, 0.31))
    for e in range(1, 63):
        tick(eng, e, (0.74, 0.76), (0.29, 0.31))
    assert recoup_takes(ex) == [], "未回归前不应触发"
    # 63-65：up_ask 跌破分段均线 → dip_seen
    for e in range(63, 66):
        tick(eng, e, (0.66, 0.68), (0.29, 0.31))
    assert eng.state.recoup_dip_seen is True, "应记录到跌破均线"
    assert recoup_takes(ex) == [], "跌破但未回到上方不应触发"
    # 66：up_ask 回到均线上方 → 触发
    tick(eng, 66, (0.74, 0.76), (0.29, 0.31))
    assert eng.state.ma_slope_latest["slope"] > 1.0
    takes = recoup_takes(ex)
    assert len(takes) == 1, f"应触发 1 笔，实际 {takes}"
    side, price, shares, _ = takes[0]
    assert side == "Up", f"方向应为 Up，实际 {side}"
    assert abs(price - 0.76) < 1e-9, f"成交价应为 0.76，实际 {price}"
    # 核心断言：固定 5 份（旧逻辑 $1 名义在 0.72 价下仅 ≈1.39 份）
    assert abs(shares - 5.0) < 1e-9, f"份数应为 5.0，实际 {shares}"
    assert eng.state.recoup_done is True
    # 67：同场不重复
    tick(eng, 67, (0.74, 0.76), (0.29, 0.31))
    assert len(recoup_takes(ex)) == 1, "一场只应扫一次"
    print("PASS test_recoup_trigger_5_shares")


def test_recoup_low_price_min_binds():
    """低价触发时 min_taker_shares > 5，应取 min_rc（保留交易所最小单约束，其它不变）。"""
    eng, ex = new_engine()
    # 首拍 mid=.10，随后 mid=.145，回归时斜率>1，仍买 lead Up；初始 edge=.40 武装。
    tick(eng, 0, (0.09, 0.11), (0.04, 0.05))
    for e in range(1, 63):
        tick(eng, e, (0.14, 0.15), (0.04, 0.05))
    # 跌破均线
    for e in range(63, 66):
        tick(eng, e, (0.12, 0.13), (0.04, 0.05))
    assert eng.state.recoup_dip_seen is True
    # 回到上方触发：up_ask=0.16 → price=0.16 → min_rc=1/0.16=6.25 > 5 → size=6.25
    tick(eng, 66, (0.15, 0.16), (0.04, 0.05))
    assert eng.state.ma_slope_latest["slope"] > 1.0
    takes = recoup_takes(ex)
    assert len(takes) == 1, f"应触发 1 笔，实际 {takes}"
    side, price, shares, _ = takes[0]
    assert abs(price - 0.16) < 1e-9, f"成交价应为 0.16，实际 {price}"
    expected = 1.0 / 0.16  # = 6.25
    assert abs(shares - expected) < 1e-6, (
        f"低价下应取最小单约束 {expected} 份（而非 5），实际 {shares}")
    assert shares > 5.0, "低价下份数应大于 5（最小单约束生效）"
    print("PASS test_recoup_low_price_min_binds")


def test_recoup_slope_below_one_buys_lag():
    """lead Up 回归但 seg_ma/ma_init<1：改买反方向 Down，并用 Down ask 定价。"""
    eng, ex = new_engine()
    events = []
    eng._write = lambda rec: events.append(rec)
    tick(eng, 0, (0.79, 0.81), (0.09, 0.11))   # ma_init_up=.80，edge=.30
    tick(eng, 50, (0.49, 0.51), (0.39, 0.41))  # Up 仍为 lead
    tick(eng, 61, (0.19, 0.21), (0.09, 0.11))  # Up ask .21 < seg_ma .50，记录 dip
    assert eng.state.recoup_dip_seen is True and recoup_takes(ex) == []
    tick(eng, 66, (0.59, 0.61), (0.09, 0.11))  # 回归 seg_ma .525，但 slope=.65625<1
    assert eng.state.ma_slope_latest["slope"] < 1.0
    takes = recoup_takes(ex)
    assert len(takes) == 1 and takes[0][0] == "Down" and takes[0][1] == 0.11
    ev = [e for e in events if e.get("event") == "dryx_recoup"]
    assert len(ev) == 1 and ev[0]["direction"] == "lag"
    assert ev[0]["signal_side"] == "Up" and ev[0]["signal_ask"] == 0.61
    assert ev[0]["side"] == "Down" and ev[0]["ask"] == 0.11
    print("PASS test_recoup_slope_below_one_buys_lag")


def test_recoup_slope_equal_one_waits():
    """斜率恰为1时不下单，dip保留；下一拍斜率>1后仍可买lead。"""
    eng, ex = new_engine()
    tick(eng, 0, (0.69, 0.71), (0.29, 0.31))   # ma_init=.70，edge=.20
    tick(eng, 50, (0.79, 0.81), (0.29, 0.31))  # mid=.80
    tick(eng, 61, (0.59, 0.61), (0.29, 0.31))  # seg_ma=.70，ask .61跌破
    tick(eng, 66, (0.69, 0.71), (0.29, 0.31))  # seg_ma=.70，slope=1，ask .71回归
    assert abs(eng.state.ma_slope_latest["slope"] - 1.0) < 1e-9
    assert recoup_takes(ex) == [] and eng.state.recoup_done is False
    tick(eng, 67, (0.79, 0.81), (0.29, 0.31))  # seg_ma=.72，slope>1，重新满足方向
    takes = recoup_takes(ex)
    assert len(takes) == 1 and takes[0][0] == "Up" and takes[0][1] == 0.81
    print("PASS test_recoup_slope_equal_one_waits")


def main():
    test_recoup_trigger_5_shares()
    test_recoup_low_price_min_binds()
    test_recoup_slope_below_one_buys_lag()
    test_recoup_slope_equal_one_waits()
    E.time.time = _orig_time
    print("\nALL RECOUP TESTS PASSED")


if __name__ == "__main__":
    main()
