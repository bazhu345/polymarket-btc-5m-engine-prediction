# -*- coding: utf-8 -*-
"""时段闸门数据生成器（DryX 侧栏 /api/slot_gate 的数据源）。

从 polyedgefinder 拉取 BTC 5m 的 90 天时段统计，计算当前 5m 槽的
Edge/星级/强度与「建议仓位系数」，写入 data/slot_gate.json。
dashboard.py 的 /api/slot_gate 只读这个文件（不阻塞请求）。

仓位系数（已定口径，只降杠杆、不阻断）：
    strength < 4   → 0.3
    4 ≤ strength < 6 → 0.6
    strength ≥ 6   → 1.0

用法：
    python slot_gate.py            # 生成一次
    python slot_gate.py --loop 300 # 每 300 秒刷新
"""
import argparse, json, math, os, time
import urllib.request, gzip, io
from datetime import datetime, timezone, timedelta

BASE = "https://polyedgefinder.co"
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "data", "slot_gate.json")
HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0",
       "Accept": "application/json", "Referer": BASE + "/edge?coin=btc&tf=5m&days=90"}

STAR_W = {3: 1.0, 2: 0.8, 1: 0.5, 0: 0.1}


def _get(path):
    req = urllib.request.Request(BASE + path, headers=HDR)
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        return json.loads(raw.decode("utf-8", "ignore"))


def et_now():
    u = datetime.now(timezone.utc)
    y = u.year
    mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
    d0 = mar1 + timedelta(days=(6 - mar1.weekday()) % 7) + timedelta(days=7, hours=7)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    d1 = nov1 + timedelta(days=(6 - nov1.weekday()) % 7, hours=6)
    off = -4 if d0 <= u < d1 else -5
    return u.astimezone(timezone(timedelta(hours=off)))


def slot_of_ts(ts):
    """UTC epoch -> 该时刻 ET 的 5m 槽起始分钟（0..1435）。"""
    u = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    y = u.year
    mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
    d0 = mar1 + timedelta(days=(6 - mar1.weekday()) % 7) + timedelta(days=7, hours=7)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    d1 = nov1 + timedelta(days=(6 - nov1.weekday()) % 7, hours=6)
    off = -4 if d0 <= u < d1 else -5
    et = u.astimezone(timezone(timedelta(hours=off)))
    return (et.hour * 60 + et.minute) // 5 * 5


def strength(edge, stars, n):
    return round((0.40 * min(abs(edge or 0) / 20, 1) + 0.35 * STAR_W[stars] +
                  0.25 * min(n / 90, 1)) * 100) / 10


def coef_of(st):
    return 0.3 if st < 4 else (0.6 if st < 6 else 1.0)


def label(minutes):
    def fmt(m):
        m %= 1440
        h, mm = divmod(m, 60)
        return f"{(h % 12) or 12}:{mm:02d}{'AM' if h < 12 else 'PM'}"
    return f"{fmt(minutes)}-{fmt(minutes + 5)} ET"


def build():
    now = et_now()
    slot = (now.hour * 60 + now.minute) // 5 * 5
    stats = _get("/api/history/stats?days=90&coin=btc&tf=5m")
    rows = {s["slotMinutes"]: s for s in stats["slots"]}
    s = rows.get(slot)
    if not s:
        raise RuntimeError(f"slot {slot} 不在 stats 中")

    st = strength(s["edge"], s["stars"], s["total"])
    # 星期几的统计（0=周日）
    dow = int((now.weekday() + 1) % 7)
    by_day = s.get("byDay") or {}
    best_day = None
    if by_day:
        k, v = max(by_day.items(), key=lambda kv: abs(kv[1].get("edge") or 0))
        best_day = {"day": int(k), "upPct": v.get("upPct"), "n": v.get("total"),
                    "stars": v.get("stars"), "edge": v.get("edge")}

    try:
        ups = _get("/api/upcoming?coin=btc&tf=5m&period=90")["data"]
    except Exception:
        ups = []
    nxt = []
    for u in ups:
        if (u.get("startsIn") or 0) < 0:   # 跳过已开始的槽（由 current 单列）
            continue
        ts = u.get("ts")
        m = u.get("slotMinutes")
        if m is None and ts:
            m = slot_of_ts(ts)
        # 统一用 90 天 stats 的星级/edge（与 current 同源）；缺失再用 upcoming 自带字段兜底
        r = rows.get(m)
        if r:
            edge, up_pct, n, stars = r["edge"], r["upPct"], r["total"], r["stars"]
        else:
            edge, up_pct = u.get("edge"), u.get("upPct")
            n, stars = u.get("total"), u.get("stars")
            if None in (edge, n, stars):
                continue
        st_u = strength(edge, stars, n)
        nxt.append({"slot": m, "label": u.get("slotTime") or label(m),
                    "startTs": ts, "upPct": up_pct, "n": n, "edge": edge,
                    "stars": stars, "strength": st_u, "coef": coef_of(st_u)})
        if len(nxt) >= 6:
            break

    recent = [[(m.get("endDateStr") or "")[5:], "U" if m.get("winner") == "UP" else "D"]
              for m in reversed((s.get("recentMarkets") or [])[:20])]

    payload = {
        "ok": True,
        "generated_at": int(time.time()),
        "et": {"hhmm": now.strftime("%H:%M"), "slot": slot, "label": label(slot), "dow": dow},
        "current": {
            "slot": slot, "label": label(slot),
            "upPct": s["upPct"], "downPct": s["downPct"], "n": s["total"],
            "z": s["z"], "pValue": s.get("pValue"), "stars": s["stars"],
            "edge": s["edge"], "avgVolume": s.get("avgVolume"),
            "strength": st, "coef": coef_of(st), "blocked": st < 6,
            "byDay": by_day, "bestDay": best_day, "recent": recent,
            "todayDow": dow,
        },
        "upcoming": nxt,
        "rule": {"bands": [[4, 0.3], [6, 0.6], [10, 1.0]],
                 "note": "闸门只调整仓位，不改方向、不阻断"},
        "source": "polyedgefinder.co/api/history/stats?coin=btc&tf=5m&days=90",
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    return payload


def _emit():
    p = build()
    c = p["current"]
    print(f"{p['et']['hhmm']} ET  {c['label']}  强度 {c['strength']}/10  "
          f"系数 ×{c['coef']}  Edge {c['edge']:+.1f}  n={c['n']}")
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="固定间隔刷新秒数；0=只跑一次")
    ap.add_argument("--front-load", action="store_true",
                    help="开盘节奏：每场开盘后前 --front-window 秒内每 --front-step 秒刷新，其余休眠到下一场")
    ap.add_argument("--front-window", type=int, default=60, help="开盘后高频刷新窗口（秒）")
    ap.add_argument("--front-step", type=int, default=5, help="窗口内刷新间隔（秒）")
    a = ap.parse_args()

    if a.front_load:
        print(f"时段闸门：开盘后前 {a.front_window}s 每 {a.front_step}s 刷新，其余休眠（Ctrl+C 退出）")
        while True:
            phase = time.time() % 300          # 距本场开盘秒数（市场按 5min UTC 整点切）
            if phase < a.front_window:
                t0 = time.time()
                try:
                    _emit()
                except Exception as e:
                    print("失败:", e)
                # 按目标时刻调度：用 5s 减去本次 build 耗时，保证实际间隔贴近 --front-step
                time.sleep(max(0.5, a.front_step - (time.time() - t0)))
            else:
                time.sleep(max(1.0, 300 - phase + 0.5))
        return

    while True:
        try:
            _emit()
        except Exception as e:
            print("失败:", e)
        if a.loop <= 0:
            break
        time.sleep(a.loop)


if __name__ == "__main__":
    main()
