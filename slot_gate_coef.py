# -*- coding: utf-8 -*-
"""时段闸门仓位系数读取器（给 engine 用）。

读取 data/slot_gate.json（由 slot_gate.py 生成）里的 current.coef：
    强度 < 4 → 0.3 ；4–6 → 0.6 ；≥6 → 1.0
只降杠杆，不改方向、不阻断下单。

设计约束：
  - 文件按 mtime 缓存，避免每笔订单都读盘
  - 文件缺失 / 解析失败 / 数据超过 30 分钟未更新 → 回退 1.0（等于不生效）
  - 系数夹在 [0.1, 1.0]，任何异常值都不会放大仓位
"""
import json
import os
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(ROOT, "data", "slot_gate.json")
MAX_AGE = 1800.0     # 30 分钟未刷新视为失效
_cache = {"mtime": 0.0, "coef": 1.0}


def current(default: float = 1.0, max_age: float = MAX_AGE) -> float:
    try:
        st = os.stat(PATH)
    except OSError:
        return default
    if st.st_mtime != _cache["mtime"]:
        try:
            with open(PATH, encoding="utf-8") as f:
                j = json.load(f)
            c = (j.get("current") or {}).get("coef")
            c = float(c) if c is not None else default
            _cache["coef"] = min(1.0, max(0.1, c))
        except Exception:
            _cache["coef"] = default
        _cache["mtime"] = st.st_mtime
    if time.time() - st.st_mtime > max_age:
        return default
    return _cache["coef"]
