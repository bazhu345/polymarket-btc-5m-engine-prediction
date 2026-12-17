"""LATE60 策略单元测试：120s 后交叉 + 满 60s + lead ask 破前均线高点 → taker 5 份 + 条件对冲。

运行：python test_late60.py
依赖：与 engine.py 同目录，直接 import。monkeypatch engine.time.time 控制 elapsed。
"""
from __future__ import annotations

import os
import sys
import time as _time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as E
import config

# ---------- 常量 ----------
START = 100000.0
TOK_U, TOK_D = "tok_up", "tok_down"
MARKET = {"slug": "test_late60", "tokens": {"Up": TOK_U, "Down": TOK_D},
          "start_ts": START, "end_ts": START + 300}


# ---------- Mock ----------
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
        self.takes = []          # list[(side, price, shares, reason)]
        self.makers = []         # list[_Order]
        self.cancelled = []      # list[reason]
        self._oid = 5000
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
        o = _Order(self._oid, side, float(price), float(shares), reason)
        self.makers.append(o)
        self._pending[o.order_id] = o
        return o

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


# ---------- 测试工具 ----------
_orig_time = E.time.time


class _DummyRisk:
    """隔离实盘风控：不读不写 data/dryx_risk.json，tripped 恒为 False。"""
    tripped = False
    today_cost = 0.0

    def record(self, add):
        self.today_cost += add

    def roll(self):
        pass

    def status(self):
        return {"date": "", "today_pnl": 0.0, "limit_usd": 0.0,
                "trades": 0, "tripped": False}

    def _load(self):
        return {}

    def _save(self):
        pass


def _patch_cfg():
    """只保留 LATE60，关掉其它策略与价差/深度过滤，避免干扰断言。"""
    # 隔离 runtime_params：防止 data/runtime_params.json 覆盖测试 config
    E.runtime_params.refresh = lambda: None
    E.runtime_params.ensure = lambda: None
    # 隔离风控：不读写 data/dryx_risk.json
    E.DryXRiskGuard = _DummyRisk
    for name in ("DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED",
                 "DRYX_MANY_CROSS_ENABLED", "DRYX_CROSS9_ENABLED",
                 "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED",
                 "DRYX_BREAK05_HEDGE_ENABLED", "DRYX_MA_BREAK_ENABLED",
                 "DRYX_RECOUP_ENABLED", "DRYX_REV50_ENABLED", "DRYX_SLOPE15_ENABLED",
                 "DRYX_SLOPEX_ENABLED", "DRYX_BREAK90_ENABLED", "DRYX_SLOPE145_ENABLED", "LATE_ENTRY_ENABLED",
                 "ENTRY_STOP_ENABLED", "STOP_DRAWDOWN_EXIT_ENABLED"):
        setattr(config, name, 0)
    config.DRYX_LATE60_ENABLED = 1
    config.DRYX_SPREAD_MAX = 0.0
    config.DRYX_DEPTH_MIN = 0.0
    config.TAKER_FEE_RATE = 0.0   # 费率归零，成交价=ask，断言干净
    config.DRYX_LATE60_CROSS_AFTER = 120.0
    config.DRYX_LATE60_WAIT = 60.0
    config.DRYX_LATE60_DEADLINE = 238.0
    config.DRYX_LATE60_SHARES = 5.0
    config.DRYX_LATE60_HEDGE_GAP = 0.10
    config.DRYX_LATE60_HEDGE_MAX_PRICE = 0.80


def new_engine():
    _patch_cfg()
    E.time.time = _orig_time  # 先恢复，避免串场
    ex = FakeExec()
    eng = E.DryXEngine(executor=ex)
    eng._write = lambda rec: None  # 不写 jsonl，保持测试干净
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


def l60_takes(ex):
    return [t for t in ex.takes if t[3] == "dryx_late60"]


def l60_hedge_makers(ex):
    return [m for m in ex.makers if m.reason == "dryx_late60_hedge"]


def l60_hedge_takes(ex):
    return [t for t in ex.takes if t[3] == "dryx_late60_hedge"]


# ---------- 场景 ----------
def test_basic_trigger_with_hedge():
    """120s 交叉(Down) + 满60s + dn_ask 破前高 0.6 → taker Down 5份；价0.62<0.8 挂 Up@0.28 5份。"""
    eng, ex = new_engine()
    # 0-119：Up 领先，mid 0.60/0.40 → ma_line_high≈0.60
    for e in range(0, 120):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    # 120：Down 上穿交叉 → bench 冻结 0.60, side=down
    tick(eng, 120, (0.59, 0.61), (0.62, 0.64))
    # 121-179：Down 领先，dn_ask 0.59 不破 0.60，且未满 60s
    for e in range(121, 180):
        tick(eng, e, (0.40, 0.41), (0.58, 0.59))
    assert l60_takes(ex) == [], "未满 60s 不应触发"
    # 180：满 60s，dn_ask=0.62 > bench 0.60 → 触发
    tick(eng, 180, (0.39, 0.40), (0.61, 0.62))
    takes = l60_takes(ex)
    assert len(takes) == 1, f"应触发 1 笔 taker，实际 {takes}"
    side, price, shares, _ = takes[0]
    assert side == "Down" and abs(price - 0.62) < 1e-9 and abs(shares - 5.0) < 1e-9
    assert eng.state.late60_seq == 1
    assert eng.state.late60_fired_cross_at == 120
    # 对冲：成交价 0.62 < 0.8 → 挂反向 Up @ 1-0.62-0.1=0.28，5 份
    makers = l60_hedge_makers(ex)
    assert len(makers) == 1, f"应挂 1 笔对冲，实际 {[(m.side,m.price,m.shares) for m in makers]}"
    m = makers[0]
    assert m.side == "Up" and abs(m.price - 0.28) < 1e-9 and abs(m.shares - 5.0) < 1e-9
    assert eng.state.late60_hedge_id is not None
    assert eng.state.late60_pending_hedge is False
    # 181 同交叉不重复
    tick(eng, 181, (0.39, 0.40), (0.61, 0.62))
    assert len(l60_takes(ex)) == 1, "同交叉不应重复触发"
    print("PASS test_basic_trigger_with_hedge")


def test_no_hedge_when_price_high():
    """成交价 ≥ 0.8 不挂对冲。bench≈0.85，突破价 0.88。"""
    eng, ex = new_engine()
    for e in range(0, 120):
        tick(eng, e, (0.84, 0.86), (0.14, 0.16))  # up mid 0.85 → ma_line_high≈0.85
    tick(eng, 120, (0.84, 0.86), (0.87, 0.89))   # 交叉 down，bench 冻结 0.85
    for e in range(121, 180):
        tick(eng, e, (0.14, 0.16), (0.83, 0.84))  # dn_ask 0.84 < 0.85 不破
    assert l60_takes(ex) == []
    tick(eng, 180, (0.13, 0.14), (0.87, 0.88))   # dn_ask 0.88 > 0.85，价 0.88 ≥ 0.8
    takes = l60_takes(ex)
    assert len(takes) == 1 and abs(takes[0][1] - 0.88) < 1e-9
    assert eng.state.late60_pending_hedge is False
    assert l60_hedge_makers(ex) == [] and l60_hedge_takes(ex) == [], "价≥0.8 不应挂对冲"
    print("PASS test_no_hedge_when_price_high")


def test_cross_before_120_not_armed():
    """交叉发生在 120s 前不武装；即使满 60s + 突破也不触发。"""
    eng, ex = new_engine()
    for e in range(0, 100):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 100, (0.59, 0.61), (0.62, 0.64))   # 交叉 @100 < 120
    for e in range(101, 160):
        tick(eng, e, (0.40, 0.41), (0.58, 0.59))
    tick(eng, 160, (0.39, 0.40), (0.61, 0.62))   # 满 60s(160-100) 且突破，但交叉<120 → 不触发
    assert l60_takes(ex) == [], "120s 前交叉不应武装"
    print("PASS test_cross_before_120_not_armed")


def test_ask_not_break_no_trigger():
    """满 60s 但 ask 未突破前高 → 不触发。"""
    eng, ex = new_engine()
    for e in range(0, 120):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 120, (0.59, 0.61), (0.62, 0.64))
    for e in range(121, 200):
        tick(eng, e, (0.40, 0.41), (0.58, 0.59))  # dn_ask 0.59 始终 < bench 0.60
    assert l60_takes(ex) == [], "ask 未破前高不应触发"
    print("PASS test_ask_not_break_no_trigger")


def test_deadline_238():
    """238s 后即使条件满足也不激活。"""
    eng, ex = new_engine()
    for e in range(0, 120):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 120, (0.59, 0.61), (0.62, 0.64))
    # 121-238：dn_ask 不破
    for e in range(121, 239):
        tick(eng, e, (0.40, 0.41), (0.58, 0.59))
    assert l60_takes(ex) == []
    # 240：已满 60s 且突破，但 elapsed=240 > 238 → 不触发
    tick(eng, 240, (0.39, 0.40), (0.61, 0.62))
    assert l60_takes(ex) == [], "238s 后不应激活"
    print("PASS test_deadline_238")


def test_new_cross_rearm():
    """新交叉重新计时武装，可触发第 2 笔（临时放宽截止到 400 以容纳第二笔时间窗）。"""
    config.DRYX_LATE60_DEADLINE = 400.0
    eng, ex = new_engine()
    config.DRYX_LATE60_DEADLINE = 400.0  # new_engine 会重置，再覆盖
    for e in range(0, 120):
        tick(eng, e, (0.59, 0.61), (0.39, 0.41))
    tick(eng, 120, (0.59, 0.61), (0.62, 0.64))   # 交叉 Down @120
    for e in range(121, 180):
        tick(eng, e, (0.40, 0.41), (0.58, 0.59))
    tick(eng, 180, (0.39, 0.40), (0.61, 0.62))   # 第 1 笔触发
    assert len(l60_takes(ex)) == 1
    # 181：Up 上穿，新交叉 @181 → last_cross_at=181, side=up
    tick(eng, 181, (0.63, 0.64), (0.40, 0.41))
    # 182-240：Up 领先，up_ask 不破新 bench
    for e in range(182, 241):
        tick(eng, e, (0.60, 0.61), (0.40, 0.41))
    assert len(l60_takes(ex)) == 1, "新交叉未满 60s 不应触发"
    # 241：满 60s(241-181)，up_ask 破 → 第 2 笔
    tick(eng, 241, (0.65, 0.66), (0.30, 0.31))
    takes = l60_takes(ex)
    assert len(takes) == 2, f"应触发 2 笔，实际 {len(takes)}"
    assert takes[1][0] == "Up"
    assert eng.state.late60_seq == 2
    assert eng.state.late60_fired_cross_at == 181
    print("PASS test_new_cross_rearm")


def main():
    test_basic_trigger_with_hedge()
    test_no_hedge_when_price_high()
    test_cross_before_120_not_armed()
    test_ask_not_break_no_trigger()
    test_deadline_238()
    test_new_cross_rearm()
    E.time.time = _orig_time
    print("\nALL LATE60 TESTS PASSED")


if __name__ == "__main__":
    main()
