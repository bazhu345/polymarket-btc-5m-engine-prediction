"""均线斜率记录模块单元测试。

口径（经用户确认）：
- 均线：当前领先方(lead)分段均线（Up 领先用 Up，Down 领先用 Down）
- 分母：开盘第一拍对应侧 mid（ma_init_up / ma_init_dn，全场不变）
- 记录态：开盘 AFTER(60)s 无交叉，或最近一次交叉后 AFTER(60)s 无新交叉
- 每段满60s后持续记录实时斜率；下一次交叉将交叉前最后值固化为斜率1/2/...（最多5次）
- 看板显示各次编号斜率 + 当前新分段实时值，不再记录历史峰值

运行：python test_ma_slope.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_ma_slope", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


class _Fill:
    def __init__(self, ok, price, shares, notional, fee, oid):
        self.ok = ok; self.price = price; self.shares = shares
        self.notional = notional; self.fee = fee; self.order_id = oid
        self.status = "filled" if ok else "reject"; self.error = ""


class FakeExec:
    def __init__(self):
        self.takes = []
        self._oid = 5000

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
    today_cost = 0.0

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
    # 关掉所有下单策略，只保留均线斜率记录
    for name in ("DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED",
                 "DRYX_MANY_CROSS_ENABLED", "DRYX_CROSS9_ENABLED",
                 "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED",
                 "DRYX_BREAK05_HEDGE_ENABLED", "DRYX_MA_BREAK_ENABLED",
                 "DRYX_LATE60_ENABLED", "DRYX_RECOUP_ENABLED", "DRYX_REV50_ENABLED",
                 "DRYX_SLOPE15_ENABLED", "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED",
                 "LATE_ENTRY_ENABLED", "ENTRY_STOP_ENABLED",
                 "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_MA_SLOPE_ENABLED = 1
    config.DRYX_MA_SLOPE_AFTER = 60.0
    config.DRYX_SPREAD_MAX = 0.0
    config.DRYX_DEPTH_MIN = 0.0
    config.TAKER_FEE_RATE = 0.0


def new_engine():
    _patch_cfg()
    E.time.time = _orig_time
    ex = FakeExec()
    eng = E.DryXEngine(executor=ex)
    events = []
    eng._write = lambda rec: events.append(rec)   # 收集事件用于断言
    return eng, ex, events


def tick(eng, elapsed, up, dn):
    E.time.time = lambda: START + elapsed
    t = START + elapsed
    books = {
        TOK_U: {"bid": up[0], "ask": up[1], "ts": t, "ask_sz": 100},
        TOK_D: {"bid": dn[0], "ask": dn[1], "ts": t, "ask_sz": 100},
    }
    eng.on_tick(Feed(MARKET, books))


def slopes(events):
    return [r for r in events if r.get("event") == "dryx_ma_slope"]


def snapshots(events):
    return [r for r in events if r.get("event") == "dryx_ma_slope_snapshot"]


# ---------- 场景 ----------
def test_no_record_before_60():
    """开盘 60s 内（无交叉）不记录；满 60s 起开始记录。"""
    eng, ex, events = new_engine()
    for e in range(0, 60):
        tick(eng, e, (0.49, 0.51), (0.39, 0.41))   # up 领先, up_mid=0.50
    assert slopes(events) == [], "60s 前不应记录"
    tick(eng, 60, (0.49, 0.51), (0.39, 0.41))
    assert len(slopes(events)) == 1, "满 60s 应开始记录"
    print("PASS test_no_record_before_60")


def test_snapshots_at_crosses_and_current_restart():
    """两次合格分段分别在交叉时固化斜率1/2，保存值为交叉前最后一拍；新分段满60s恢复实时值。"""
    eng, ex, events = new_engine()
    for e in range(0, 60):
        tick(eng, e, (0.49, 0.51), (0.39, 0.41))   # Up mid=0.50，基准ma_init_up=0.50
    for e in range(60, 70):
        tick(eng, e, (0.59, 0.61), (0.29, 0.31))   # Up mid=0.60，60-69持续产生实时斜率
    first_current = slopes(events)
    assert len(first_current) == 10
    expected_1 = first_current[-1]
    assert expected_1["elapsed_s"] == 69 and expected_1["side"] == "up"
    assert "slope_peak" not in expected_1

    tick(eng, 70, (0.39, 0.41), (0.59, 0.61))       # 第一次交叉 @70
    saved = snapshots(events)
    assert len(saved) == 1 and saved[0]["seq"] == 1
    assert saved[0]["slope"] == expected_1["slope"], "斜率1应等于交叉前最后一拍实时值"
    assert saved[0]["slope_at"] == 69 and saved[0]["elapsed_s"] == 70
    assert len(slopes(events)) == 10, "交叉当拍属于新分段，不应立即产生实时斜率"
    assert eng.state.ma_slope_latest is None

    for e in range(71, 130):
        tick(eng, e, (0.39, 0.41), (0.59, 0.61))    # 新分段不足60s，不记录
    assert len(slopes(events)) == 10
    for e in range(130, 140):
        tick(eng, e, (0.39, 0.41), (0.59, 0.61))    # 第二段130-139共10拍实时值
    second_current = slopes(events)
    assert len(second_current) == 20
    expected_2 = second_current[-1]
    assert expected_2["elapsed_s"] == 139 and expected_2["side"] == "down"

    tick(eng, 140, (0.59, 0.61), (0.39, 0.41))      # 第二次交叉 @140
    saved = snapshots(events)
    assert len(saved) == 2 and saved[1]["seq"] == 2
    assert saved[1]["slope"] == expected_2["slope"], "斜率2应等于第二次交叉前最后一拍实时值"
    assert saved[1]["slope_at"] == 139 and saved[1]["elapsed_s"] == 140
    assert len(slopes(events)) == 20

    for e in range(141, 200):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    assert len(slopes(events)) == 20
    tick(eng, 200, (0.59, 0.61), (0.39, 0.41))      # 第三段满60s，实时值重新出现
    assert len(slopes(events)) == 21
    assert slopes(events)[-1]["elapsed_s"] == 200
    assert len(snapshots(events)) == 2, "未发生下一次交叉前不应新增编号斜率"
    print("PASS test_snapshots_at_crosses_and_current_restart")


def test_cross_wait_60():
    """发生交叉后需重新等 60s 才恢复记录。"""
    eng, ex, events = new_engine()
    for e in range(0, 60):
        tick(eng, e, (0.49, 0.51), (0.39, 0.41))   # up 领先
    tick(eng, 60, (0.39, 0.41), (0.59, 0.61))       # Down 上穿交叉 @60
    n_at_cross = len(slopes(events))
    for e in range(61, 120):
        tick(eng, e, (0.39, 0.41), (0.59, 0.61))    # 交叉后 <60s
    assert len(slopes(events)) == n_at_cross, "交叉后 60s 内不应记录"
    tick(eng, 120, (0.39, 0.41), (0.59, 0.61))      # 满 60s
    assert len(slopes(events)) == n_at_cross + 1, "交叉后满 60s 应恢复记录"
    print("PASS test_cross_wait_60")


def test_down_side_uses_dn_init():
    """Down 领先：分母=开盘 dn_mid；side=down。"""
    eng, ex, events = new_engine()
    for e in range(0, 61):
        tick(eng, e, (0.29, 0.31), (0.59, 0.61))    # dn 领先, dn_mid=0.60 → ma_init_dn=0.60
    s = slopes(events)
    assert len(s) >= 1
    r = s[-1]
    assert r["side"] == "down"
    assert abs(r["ma_init"] - 0.60) < 1e-9, "Down 侧分母应为开盘 dn_mid=0.60"
    assert abs(r["slope"] - 1.0) < 1e-9, "dn_mid 恒定则 seg=init, slope=1"
    print("PASS test_down_side_uses_dn_init")


def main():
    test_no_record_before_60()
    test_snapshots_at_crosses_and_current_restart()
    test_cross_wait_60()
    test_down_side_uses_dn_init()
    E.time.time = _orig_time
    print("\nALL MA_SLOPE TESTS PASSED")


if __name__ == "__main__":
    main()
