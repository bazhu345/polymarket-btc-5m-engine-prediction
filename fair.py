# -*- coding: utf-8 -*-
"""公允定价（数字期权近似）：读 btc_feed 落盘的 btc_ticks_*.jsonl，提供现货、滚动 σ、P_up。

与 btc_feed 解耦：只做文件增量读取，不占网络、不阻塞交易主循环。
公式：P_up = Φ( ln(S/K) / (σ√τ) )，τ = 剩余分钟 / 525600，σ 由近 60 根 1 分钟收盘年化。
"""
import json
import math
import os
import time
from collections import deque
from pathlib import Path

import config

MIN_PER_YEAR = 525_600.0


class FairPricer:
    def __init__(self, data_dir, window_min=60, sigma_method="garch",
                 garch_alpha=0.08, garch_beta=0.91, garch_omega_win=1440):
        self.dir = Path(data_dir)
        self.window_min = window_min
        self.price = None
        self.twap = None
        self.last_ts = None
        self._path = None
        self._offset = 0
        self._minute_close = {}
        # GARCH(1,1) 状态：σ 用一步预测，α/β 固定，ω 由滚动目标方差解出；数据不足降级滚动 σ
        self.sigma_method = sigma_method
        self._g_alpha = garch_alpha
        self._g_beta = garch_beta
        self._g_win = garch_omega_win
        self._r2 = deque(maxlen=garch_omega_win)
        self._garch_var = None     # 当前条件方差（未年化）
        self._prev_close = None    # 上一根已收盘 1m 的收盘价（用于算收益）
        self._last_min = None      # 上一 tick 所属分钟键，用于检测分钟切换

    def _today_path(self):
        return self.dir / ("btc_ticks_%s.jsonl" % time.strftime("%Y%m%d"))

    def update(self):
        """增量读取行情文件，更新最新价与分钟收盘序列。返回是否有有效价格。"""
        p = self._today_path()
        try:
            if p != self._path:
                self._path = p
                self._minute_close = {}
                self._last_min = None      # 新的一天：重新对齐分钟边界（GARCH 方差状态保留）
                size = p.stat().st_size if p.exists() else 0
                # 重启后只回读最近 8MB（约 6 小时），避免首次解析整天文件阻塞 tick
                self._offset = max(0, size - 8_000_000)
            if not p.exists():
                return self.price is not None
            size = p.stat().st_size
            if size < self._offset:
                self._offset = 0
            if size == self._offset:
                return self.price is not None
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                fh.seek(self._offset)
                if self._offset > 0:
                    fh.readline()  # 丢弃可能被截断的首行
                for line in fh:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    px, ts = r.get("price"), r.get("ts")
                    if not px or not ts:
                        continue
                    self.price = float(px)
                    self.last_ts = float(ts)
                    tw = r.get("twap")
                    self.twap = float(tw) if tw else self.price
                    mk = int(float(ts) // 60) * 60
                    # 分钟切换：上一分钟收盘已定稿（最后一个 tick 价），喂给 GARCH 递推
                    if self._last_min is not None and mk != self._last_min:
                        self._garch_feed(self._last_min)
                    self._last_min = mk
                    self._minute_close[mk] = self.price
                self._offset = fh.tell()
        except OSError:
            return self.price is not None
        cut = int(time.time() // 60) * 60 - (self.window_min + 5) * 60
        for k in [k for k in self._minute_close if k < cut]:
            self._minute_close.pop(k, None)
        return self.price is not None

    def _garch_feed(self, min_key):
        """分钟收盘定稿后调用：把该分钟收益喂入 GARCH(1,1)，更新条件方差。
        σ²_t = ω + α·r²_{t-1} + β·σ²_{t-1}；ω 由滚动目标方差 target·(1-α-β) 解出。"""
        close = self._minute_close.get(min_key)
        if not close or close <= 0:
            return
        if self._prev_close is None or self._prev_close <= 0:
            self._prev_close = close
            return
        r = math.log(close / self._prev_close)
        self._prev_close = close
        r2 = r * r
        self._r2.append(r2)
        if len(self._r2) < self._g_win:
            return
        target = sum(self._r2) / len(self._r2)            # 滚动目标方差（未年化）
        omega = target * (1.0 - self._g_alpha - self._g_beta)
        if omega < 0:
            omega = 0.0
        prev = self._garch_var if self._garch_var is not None else target
        self._garch_var = omega + self._g_alpha * r2 + self._g_beta * prev

    def spot(self):
        # 行情陈旧（btc_feed 停止 >180s）时返回 None，避免用旧价误算公允价
        if self.last_ts and time.time() - self.last_ts > 180:
            return None
        return self.twap or self.price

    def sigma(self):
        """年化波动率。garch=GARCH(1,1) 一步预测（数据不足降级）；rolling=近 window_min 根年化标准差。"""
        if self.sigma_method == "garch" and self._garch_var is not None and self._garch_var > 0:
            return math.sqrt(self._garch_var * MIN_PER_YEAR)
        ks = sorted(self._minute_close)
        if len(ks) < 5:
            return None
        cs = [self._minute_close[k] for k in ks][-(self.window_min + 1):]
        rs = [math.log(cs[i] / cs[i - 1]) for i in range(1, len(cs)) if cs[i - 1] > 0]
        if len(rs) < 3:
            return None
        mu = sum(rs) / len(rs)
        var = sum((r - mu) ** 2 for r in rs) / (len(rs) - 1)
        return math.sqrt(var * MIN_PER_YEAR)

    def p_up(self, strike, now, end_ts):
        s, sig = self.spot(), self.sigma()
        if not s or not sig or sig <= 0 or not strike or strike <= 0:
            return None
        mins = max((end_ts - now) / 60.0, 1.0 / 60.0)
        tau = mins / MIN_PER_YEAR
        z = math.log(s / strike) / (sig * math.sqrt(tau))
        p = 0.5 * (1 + math.erf(z / math.sqrt(2)))
        return min(0.97, max(0.03, p))  # 厚尾截断：避免 0.98+ 的虚高概率

    @staticmethod
    def edge(p_side, ask, fee_rate=0.05):
        return p_side - ask - fee_rate * ask * (1 - ask)

    @staticmethod
    def calibrate(p):
        """Platt 校准 P_side（只用于买入方向的 p_side/edge，p_up 保留原始以保证两侧互补）。

        fair_calib.py 用历史成交（p_side vs 实际胜负）拟合：p_cal = sigmoid(a*logit(p)+b)。
        开关与参数见 config.DRYX_FAIR_CAL_*。
        """
        if p is None or not getattr(config, "DRYX_FAIR_CAL_ENABLED", 0):
            return p
        a = float(getattr(config, "DRYX_FAIR_CAL_A", 1.0))
        b = float(getattr(config, "DRYX_FAIR_CAL_B", 0.0))
        q = min(1 - 1e-4, max(1e-4, float(p)))
        x = math.log(q / (1 - q))
        z = max(-30.0, min(30.0, a * x + b))
        return 1.0 / (1.0 + math.exp(-z))
