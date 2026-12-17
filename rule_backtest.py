"""按规则回测：合并 live + dryx 日志，统计盈亏、时段分布、公允定价 edge。

用法：python rule_backtest.py [--days 30]
"""
import argparse
import glob
import json
import os
import time
from collections import defaultdict

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
BJ_OFFSET = 8 * 3600

# 用户指定的规则清单（reason 标签 -> 展示名）
TARGET = {
    "stable": "dryx_stable", "edgecross": "dryx_edgecross", "cross20": "dryx_cross20",
    "break05": "dryx_break05", "gapcross": "dryx_gapcross", "cross100b": "dryx_cross100b",
    "start_edge": "dryx_start_edge", "lead_ma_rev": "dryx_lead_ma_rev",
    "onecross": "dryx_onecross", "manual": "manual_taker", "manual_taker": "manual_taker",
    "many_cross": "dryx_many_cross", "break90": "dryx_break90", "late290": "dryx_late290",
}
CAL_A, CAL_B = 0.598938, 0.816655


def calibrate(p):
    import math
    q = min(1 - 1e-4, max(1e-4, p))
    x = math.log(q / (1 - q))
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, CAL_A * x + CAL_B))))


def load(days):
    t0 = time.time() - days * 86400
    fills, settles = [], {}
    for path in sorted(glob.glob(os.path.join(DATA, "bazhuai_*.jsonl"))):
        mode = "live" if "bazhuai_live" in os.path.basename(path) else "test"
        try:
            if os.path.getmtime(path) < t0 - 3600:
                continue
        except OSError:
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"taker_buy"' not in line and '"settle"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("event") == "settle":
                    settles[rec.get("slug")] = rec
                elif rec.get("event") == "taker_buy":
                    rec["_mode"] = mode
                    fills.append(rec)
    rows = []
    for f in fills:
        st = settles.get(f.get("slug"))
        if not st or not st.get("winner"):
            continue
        price, shares = float(f.get("price") or 0), float(f.get("shares") or 0)
        fee = float(f.get("fee") or 0)
        if price <= 0 or shares <= 0:
            continue
        win = 1 if st["winner"] == f.get("side") else 0
        cost = price * shares + fee
        pnl = (shares if win else 0.0) - cost
        slug = f.get("slug") or ""
        try:
            start = int(slug.rsplit("-", 1)[-1])
        except ValueError:
            continue
        p_raw = f.get("p_side_raw")
        if p_raw is None:
            p_raw = f.get("p_side")
        edge_cal = None
        if p_raw is not None:
            edge_cal = calibrate(float(p_raw)) - price - fee / shares
        rows.append({
            "slug": slug, "mode": f["_mode"], "reason": f.get("reason") or "?",
            "price": price, "shares": shares, "cost": cost, "pnl": pnl, "win": win,
            "edge_cal": edge_cal, "hour": int(((start + BJ_OFFSET) % 86400) // 3600),
            "date": time.strftime("%m-%d", time.localtime(start)),
        })
    return rows


def rule_of(reason):
    r = str(reason).lower().strip()
    for pre in ("dryx_",):
        if r.startswith(pre):
            r = r[len(pre):]
    return TARGET.get(r), r


def agg(rows):
    n = len(rows)
    if not n:
        return None
    wins = sum(r["win"] for r in rows)
    pnl = sum(r["pnl"] for r in rows)
    cost = sum(r["cost"] for r in rows)
    edge = [r["edge_cal"] for r in rows if r["edge_cal"] is not None]
    return {"n": n, "win": 100.0 * wins / n, "pnl": pnl,
            "roi": (100.0 * pnl / cost) if cost else 0.0,
            "avg": pnl / n, "edge": (sum(edge) / len(edge)) if edge else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=30.0)
    ap.add_argument("--mode", default="all", choices=("all", "live", "test"))
    a = ap.parse_args()
    rows = load(a.days)
    if a.mode != "all":
        rows = [r for r in rows if r["mode"] == a.mode]
    print("样本 %d 笔成交（live+test），时间跨度 %s ~ %s\n"
          % (len(rows), rows[0]["date"] if rows else "-", rows[-1]["date"] if rows else "-"))

    # ---- 规则维度（仅用户指定规则）----
    by_rule, other = defaultdict(list), defaultdict(list)
    for r in rows:
        name, _ = rule_of(r["reason"])
        (by_rule[name] if name else other[r["reason"]]).append(r)

    print("--- A. 指定规则表现（全样本）---")
    print("%-18s %5s %7s %9s %8s %8s %8s" % ("规则", "笔数", "胜率", "净盈亏", "单笔", "ROI", "校准edge"))
    order = sorted(by_rule.items(), key=lambda kv: -sum(x["pnl"] for x in kv[1]))
    for name, seg in order:
        s = agg(seg)
        print("%-18s %5d %6.1f%% %+9.2f %+8.3f %+7.1f%% %s"
              % (name, s["n"], s["win"], s["pnl"], s["avg"], s["roi"],
                 ("%+.3f" % s["edge"]) if s["edge"] is not None else "   -"))
    missing = [v for v in set(TARGET.values()) if v not in by_rule]
    if missing:
        print("无样本：", ", ".join(sorted(missing)))

    # ---- test vs live ----
    print("\n--- B. test / 实盘 对比 ---")
    print("%-18s %18s %18s" % ("规则", "test 笔数/盈亏", "实盘 笔数/盈亏"))
    for name, seg in order:
        t = [x for x in seg if x["mode"] == "test"]
        l = [x for x in seg if x["mode"] == "live"]
        print("%-18s %18s %18s" % (
            name,
            ("%d / %+.2f" % (len(t), sum(x["pnl"] for x in t))) if t else "-",
            ("%d / %+.2f" % (len(l), sum(x["pnl"] for x in l))) if l else "-"))

    # ---- 时段（北京时间小时）----
    print("\n--- C. 时段分布（北京时间，指定规则合计）---")
    print("%-6s %6s %7s %9s %8s" % ("小时", "笔数", "胜率", "净盈亏", "单笔"))
    sel = [r for seg in by_rule.values() for r in seg]
    for h in range(24):
        seg = [r for r in sel if r["hour"] == h]
        if not seg:
            continue
        s = agg(seg)
        print("%02d:00  %6d %6.1f%% %+9.2f %+8.3f" % (h, s["n"], s["win"], s["pnl"], s["avg"]))

    print("\n--- D. 四段时段 ---")
    for lo, hi, label in ((0, 6, "00-06"), (6, 12, "06-12"), (12, 18, "12-18"), (18, 24, "18-24")):
        seg = [r for r in sel if lo <= r["hour"] < hi]
        s = agg(seg)
        if s:
            print("%s  %5d 笔  胜率 %5.1f%%  盈亏 %+8.2f  单笔 %+7.3f"
                  % (label, s["n"], s["win"], s["pnl"], s["avg"]))

    # ---- 每规则最好/最差小时 ----
    print("\n--- E. 各规则最优/最差小时（样本≥5 笔）---")
    for name, seg in order:
        hs = []
        for h in range(24):
            part = [r for r in seg if r["hour"] == h]
            if len(part) >= 5:
                hs.append((sum(x["pnl"] for x in part), h, len(part)))
        if not hs:
            continue
        hs.sort()
        worst, best = hs[0], hs[-1]
        print("%-18s 最好 %02d时 %+.2f(%d笔) | 最差 %02d时 %+.2f(%d笔)"
              % (name, best[1], best[0], best[2], worst[1], worst[0], worst[2]))

    # ---- edge 分组 ----
    print("\n--- F. 校准后 edge 与盈亏的关系（指定规则）---")
    with_edge = [r for r in sel if r["edge_cal"] is not None]
    bounds = [(-9, -0.05), (-0.05, 0), (0, 0.05), (0.05, 0.1), (0.1, 9)]
    for lo, hi in bounds:
        seg = [r for r in with_edge if lo <= r["edge_cal"] < hi]
        s = agg(seg)
        if s:
            print("edge %+.2f~%+.2f  %4d 笔  胜率 %5.1f%%  盈亏 %+8.2f  单笔 %+7.3f"
                  % (lo, hi, s["n"], s["win"], s["pnl"], s["avg"]))

    # ---- 未映射标签 ----
    if other:
        print("\n--- G. 其他规则（未在清单内，仅供参考）---")
        for name, seg in sorted(other.items(), key=lambda kv: -sum(x["pnl"] for x in kv[1]))[:12]:
            s = agg(seg)
            print("%-18s %4d 笔  胜率 %5.1f%%  盈亏 %+8.2f" % (name, s["n"], s["win"], s["pnl"]))


if __name__ == "__main__":
    main()
