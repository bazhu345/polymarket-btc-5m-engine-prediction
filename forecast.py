"""本场 t=150s 的定点预测（与看板「预测」卡片同口径），供引擎 dryx_forecast150s 使用。

口径：取本场 148s 起的第一条 yuce 预测，按对数收益折算到 t=300s 的价格；
与开场 BTC 价格比较得到看多/看空，与看板显示完全一致。
"""

import json
import math
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

_CACHE = {}
_CACHE_AT = {}
_MISS_AT = {}
_OPEN = {}
_EARLY = {}
_EARLY_AT = {}


def _tail(path, n=1200):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            block = min(size, 1 << 20)
            fh.seek(size - block)
            data = fh.read().decode("utf-8", "ignore")
    except OSError:
        return []
    return data.splitlines()[-n:]


def _open_price(start_ts, rows):
    for line in rows:
        try:
            rec = json.loads(line)
            ts = float(rec.get("ts") or 0)
        except (ValueError, TypeError):
            continue
        if ts < start_ts - 5:
            continue
        if ts > start_ts + 320:
            break
        val = rec.get("twap") or rec.get("price")
        if val:
            return float(val)
    return None


def open_price(start_ts):
    """开场目标价（起点后第一条 twap/price），按场次缓存。"""
    if start_ts in _OPEN:
        return _OPEN[start_ts]
    day = time.strftime("%Y%m%d", time.localtime(start_ts))
    p = _open_price(start_ts, _tail(DATA / ("btc_ticks_%s.jsonl" % day), 3000))
    if p is not None:
        _OPEN[start_ts] = p
    return p


def early_signals(start_ts, ttl=0.5):
    """本场 60–290s 的逐 10s 预测（按时间升序），折算到本场 t=300s 的价格。

    每条：offset_s / pred / view / gate / reason / anchor / at。
    """
    now = time.time()
    if start_ts in _EARLY and now - _EARLY_AT.get(start_ts, 0.0) < ttl:
        return _EARLY[start_ts]
    if now < start_ts + 58:
        return []
    open_p = open_price(start_ts)
    day = time.strftime("%Y%m%d", time.localtime(start_ts))
    picks = {}
    for line in _tail(DATA / ("yuce_preds_%s.jsonl" % day)):
        try:
            rec = json.loads(line)
            t = float(rec.get("ts")) / 1000.0
        except (ValueError, TypeError):
            continue
        if not (start_ts - 5 <= t < start_ts + 300):
            continue
        off = t - start_ts
        slot = int(round(off / 10.0)) * 10   # ts 略早于整点（约 59.6s 归入 60s 档）
        if slot < 60 or slot > 290:         # 60s 起、290s 止（与看板早段预测块一致）
            continue
        try:
            anchor = float(rec.get("price"))
            lr = float(rec.get("pred_log_return") or 0.0)
        except (TypeError, ValueError):
            continue
        pred = anchor * math.exp(lr * (300.0 - off) / 300.0)
        item = {
            "offset_s": slot,
            "pred": round(pred, 2),
            "view": "long" if (open_p is None or pred >= open_p) else "short",
            "gate": str(rec.get("gate_decision") or ""),
            "reason": str(rec.get("rejection_reason") or ""),
            "anchor": round(anchor, 2),
            "at": time.strftime("%H:%M:%S", time.localtime(t)),
        }
        prev = picks.get(slot)
        if prev is None or abs(off - slot) < prev[0]:
            picks[slot] = (abs(off - slot), item)
    out = [picks[k][1] for k in sorted(picks)]
    _EARLY[start_ts] = out
    _EARLY_AT[start_ts] = now
    return out


def first_early_trade(start_ts):
    """本场 60–290s 第一条模型门控 TRADE 的预测；没有则 None。"""
    for sig in early_signals(start_ts):
        if str(sig.get("gate") or "").upper() == "TRADE":
            return sig
    return None


def agreement_fallback(start_ts):
    """145s 起评估：若 145s 前无 TRADE，且最近连续三次预测为同向 agreement → 返回第三条信号；否则 None。

    145s 前的最近预测也参与连续计数（如 130s/140s/150s 三档同向 agreement 于 150s 达标）。
    """
    sigs = early_signals(start_ts)
    if len(sigs) < 3:
        return None
    if any(s["offset_s"] <= 140 and str(s.get("gate") or "").upper() == "TRADE"
           for s in sigs):
        return None
    last3 = sigs[-3:]
    for a, b in zip(last3, last3[1:]):
        if b["offset_s"] - a["offset_s"] != 10:
            return None
    if len({s.get("view") for s in last3}) != 1:
        return None
    for s in last3:
        is_agree = (str(s.get("gate") or "").upper() != "TRADE"
                    and str(s.get("reason") or "").strip().lower() == "agreement")
        if not is_agree:
            return None
    out = dict(last3[-1])
    out["source"] = "agreement"
    out["run_offsets"] = [x["offset_s"] for x in last3]
    return out


def frozen(start_ts, ttl=60.0):
    """返回 {'view': long/short, 'pred', 'open', 'anchor', 'at'}；未到 150s 或缺数据返回 None。"""
    now = time.time()
    if start_ts in _CACHE and now - _CACHE_AT.get(start_ts, 0.0) < ttl:
        return _CACHE[start_ts]
    if start_ts in _MISS_AT and now - _MISS_AT[start_ts] < 3.0:
        return None
    if now < start_ts + 148:
        return None

    day = time.strftime("%Y%m%d", time.localtime(start_ts))
    pick = None
    for line in _tail(DATA / ("yuce_preds_%s.jsonl" % day)):
        try:
            rec = json.loads(line)
            t = float(rec.get("ts")) / 1000.0
        except (ValueError, TypeError):
            continue
        if not (start_ts - 5 <= t < start_ts + 300):
            continue
        off = t - start_ts
        if off >= 148 and (pick is None or off < pick[0]):
            pick = (off, rec)

    out = None
    if pick is not None:
        rec = pick[1]
        try:
            anchor = float(rec.get("price"))
            lr = float(rec.get("pred_log_return") or 0.0)
        except (TypeError, ValueError):
            anchor = lr = None
        if anchor is not None:
            open_p = open_price(start_ts)
            pred = anchor * math.exp(lr * 0.5)
            out = {
                "view": "long" if (open_p is None or pred >= open_p) else "short",
                "pred": round(pred, 2),
                "open": round(open_p, 2) if open_p else None,
                "anchor": round(anchor, 2),
                "at": time.strftime("%H:%M:%S",
                                    time.localtime(float(rec.get("ts") or 0) / 1000.0)),
                "offset_s": round(pick[0], 1),
            }
    if out is None:
        _MISS_AT[start_ts] = now          # 缺数据只挡 3s，避免 150s 时错过首条预测
    else:
        _CACHE[start_ts] = out
        _CACHE_AT[start_ts] = now
    return out
