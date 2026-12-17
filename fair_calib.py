"""公允定价模型校准与闸门评估。

数据：data/bazhuai_*.jsonl
  - taker_buy 事件：p_side（模型概率）、price、shares、fee、side、reason
  - settle 事件：winner（本地结算方向）
做法：
  1. 用 PAV 等渗回归拟合 p_side -> 实际胜率 的单调映射
  2. 5 折交叉验证对比 Brier 分数（原始 / 等渗 /  Platt）
  3. 用校准后的概率重算 edge，输出分布与规则表现
  4. 模拟不同 edge 阈值下的闸门效果（保留笔数 / 胜率 / 盈亏）

用法：python fair_calib.py [--days 3]
"""
import argparse
import glob
import json
import os
import random

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
BIN_SECONDS = 300


def load(days):
    import time
    t0 = time.time() - days * 86400
    fills, settles = [], {}
    for path in sorted(glob.glob(os.path.join(DATA, "bazhuai_*.jsonl"))):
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
                ev = rec.get("event")
                if ev == "settle":
                    settles[rec.get("slug")] = rec
                elif ev == "taker_buy" and (rec.get("p_side_raw") is not None
                                            or rec.get("p_side") is not None):
                    fills.append(rec)
    rows = []
    for f in fills:
        st = settles.get(f.get("slug"))
        if not st or not st.get("winner"):
            continue
        price = float(f.get("price") or 0)
        shares = float(f.get("shares") or 0)
        fee = float(f.get("fee") or 0)
        if price <= 0 or shares <= 0:
            continue
        win = 1 if st["winner"] == f.get("side") else 0
        cost = price * shares + fee
        pnl = (shares if win else 0.0) - cost
        # 优先用未校准的 p_side_raw，避免对已校准值二次校准
        p_raw = f.get("p_side_raw")
        if p_raw is None:
            p_raw = f.get("p_side")
        rows.append({
            "slug": f["slug"], "reason": f.get("reason") or "?",
            "p": float(p_raw), "price": price, "shares": shares,
            "fee_share": fee / shares, "win": win, "pnl": pnl,
            "edge_raw": float(f.get("edge")) if f.get("edge") is not None else None,
        })
    return rows


def pav(points):
    """等渗回归（PAV）。points: [(p, w)]，w 为 0/1 标签；返回分段常数函数端点。"""
    blocks = []      # [[sum_w, n, p_min, p_max]]
    for p, w in sorted(points):
        blocks.append([w, 1, p, p])
        while len(blocks) >= 2 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            b2 = blocks.pop()
            b1 = blocks.pop()
            blocks.append([b1[0] + b2[0], b1[1] + b2[1], b1[2], b2[3]])
    knots = []
    for sw, n, lo, hi in blocks:
        knots.append((lo, hi, sw / n))
    return knots


def apply_iso(knots, p):
    for lo, hi, val in knots:
        if p <= hi:
            return val
    return knots[-1][2] if knots else p


def brier(rows, mapper):
    if not rows:
        return 0.0
    return sum((mapper(r) - r["win"]) ** 2 for r in rows) / len(rows)


def _logit(p, eps=1e-4):
    import math
    p = min(1 - eps, max(eps, p))
    return math.log(p / (1 - p))


def platt_fit(rows, iters=60):
    """Platt 缩放：sigmoid(a*logit(p)+b)，牛顿法拟合两个参数。"""
    import math
    a, b = 1.0, 0.0
    xs = [_logit(r["p"]) for r in rows]
    ys = [float(r["win"]) for r in rows]
    for _ in range(iters):
        g_a = g_b = 0.0
        h_aa = h_ab = h_bb = 0.0
        for x, y in zip(xs, ys):
            z = a * x + b
            q = 1.0 / (1.0 + math.exp(-z))
            w = q * (1 - q)
            g_a += (q - y) * x
            g_b += (q - y)
            h_aa += w * x * x
            h_ab += w * x
            h_bb += w
        det = h_aa * h_bb - h_ab * h_ab
        if abs(det) < 1e-9:
            break
        da = (h_bb * g_a - h_ab * g_b) / det
        db = (h_aa * g_b - h_ab * g_a) / det
        a -= 1.0 * da
        b -= 1.0 * db
        if abs(da) < 1e-8 and abs(db) < 1e-8:
            break
    return a, b


def platt_apply(ab, p):
    import math
    a, b = ab
    z = a * _logit(p) + b
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=3.0)
    a = ap.parse_args()
    rows = load(a.days)
    if not rows:
        print("无可用样本（需要 taker_buy 同时具备 p_side 与可匹配的 settle）")
        return
    n = len(rows)
    wins = sum(r["win"] for r in rows)
    print("=== 校准样本  %d 笔 · %d 场 · 胜率 %.1f%% · 总盈亏 %+.2f ===\n"
          % (n, len({r["slug"] for r in rows}), 100.0 * wins / n,
             sum(r["pnl"] for r in rows)))

    # ---------- 校准：分桶表 ----------
    print("--- A. 原始 P 分桶 vs 实际胜率 ---")
    print("%-10s %6s %8s %9s %9s" % ("P 区间", "笔数", "平均P", "实际胜率", "偏差"))
    edges = [0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.01]
    for lo, hi in zip(edges[:-1], edges[1:]):
        seg = [r for r in rows if lo <= r["p"] < hi]
        if not seg:
            continue
        mp = sum(r["p"] for r in seg) / len(seg)
        wr = sum(r["win"] for r in seg) / len(seg)
        print("%.2f-%.2f  %6d %8.3f %8.1f%% %+8.1fpp"
              % (lo, hi, len(seg), mp, 100 * wr, 100 * (wr - mp)))

    knots = pav([(r["p"], r["win"]) for r in rows])

    # ---------- 交叉验证 Brier ----------
    random.seed(7)
    idx = list(range(n))
    random.shuffle(idx)
    folds = [idx[i::5] for i in range(5)]
    b_raw = b_iso = b_platt = b_base = 0.0
    base_rate = wins / n
    cv_pred = []          # (fold, p_iso, p_platt, row)
    for k in range(5):
        test = [rows[i] for i in folds[k]]
        train = [rows[i] for i in idx if i not in folds[k]]
        k_knots = pav([(r["p"], r["win"]) for r in train])
        k_ab = platt_fit(train)
        b_raw += brier(test, lambda r: r["p"]) * len(test)
        b_iso += brier(test, lambda r: apply_iso(k_knots, r["p"])) * len(test)
        b_platt += brier(test, lambda r: platt_apply(k_ab, r["p"])) * len(test)
        b_base += brier(test, lambda r: base_rate) * len(test)
        for r in test:
            cv_pred.append((apply_iso(k_knots, r["p"]), platt_apply(k_ab, r["p"]), r))
    print("\n--- B. 5 折交叉验证 Brier（越小越好）---")
    print("原始模型 %.5f | 等渗校准 %.5f | Platt 校准 %.5f | 常数基准 %.5f"
          % (b_raw / n, b_iso / n, b_platt / n, b_base / n))

    print("\n--- C. 等渗校准映射（原始 P -> 校准 P）---")
    for lo, hi, val in knots:
        print("  %.3f ~ %.3f  ->  %.3f" % (lo, hi, val))

    # ---------- 校准后 edge ----------
    for r in rows:
        p_cal = apply_iso(knots, r["p"])
        r["p_cal"] = p_cal
        r["edge_cal"] = p_cal - r["price"] - r["fee_share"]

    print("\n--- D. 校准后 edge 分布 ---")
    print("%-12s %6s %8s %10s" % ("edge 区间", "笔数", "胜率", "净盈亏"))
    bounds = [(-9, -0.02), (-0.02, 0), (0, 0.02), (0.02, 0.05), (0.05, 0.10), (0.10, 9)]
    for lo, hi in bounds:
        seg = [r for r in rows if lo <= r["edge_cal"] < hi]
        if not seg:
            continue
        print("%+.2f~%+.2f   %6d %7.1f%% %+9.2f"
              % (lo, hi, len(seg), 100.0 * sum(r["win"] for r in seg) / len(seg),
                 sum(r["pnl"] for r in seg)))

    # ---------- 闸门模拟 ----------
    print("\n--- E. 闸门模拟（按校准后 edge ≥ 阈值才放行）---")
    print("%-8s %6s %8s %10s %12s" % ("阈值", "保留", "胜率", "保留盈亏", "被拦盈亏"))
    for th in (-0.05, -0.03, -0.02, -0.01, 0.0, 0.01, 0.02, 0.03, 0.05):
        kept = [r for r in rows if r["edge_cal"] >= th]
        drop = [r for r in rows if r["edge_cal"] < th]
        if not kept:
            continue
        print("%+.2f     %6d %7.1f%% %+9.2f %+11.2f"
              % (th, len(kept), 100.0 * sum(r["win"] for r in kept) / len(kept),
                 sum(r["pnl"] for r in kept), sum(r["pnl"] for r in drop)))

    # ---------- 样本外闸门模拟（5 折交叉验证预测）----------
    print("\n--- E2. 样本外闸门模拟（等渗 / Platt 均为折外预测）---")
    print("%-8s %14s %14s" % ("阈值", "等渗: 保留/盈亏", "Platt: 保留/盈亏"))
    for th in (-0.05, -0.03, -0.02, -0.01, 0.0, 0.01, 0.02, 0.03, 0.05):
        out = []
        for which in (0, 1):
            kept_pnl, kept_n, kept_win = 0.0, 0, 0
            for p_iso, p_platt, r in cv_pred:
                p_c = p_iso if which == 0 else p_platt
                if p_c - r["price"] - r["fee_share"] >= th:
                    kept_pnl += r["pnl"]
                    kept_n += 1
                    kept_win += r["win"]
            out.append("%3d笔 %+8.2f" % (kept_n, kept_pnl))
        print("%+.2f     %14s %14s" % (th, out[0], out[1]))
    print("（对照：全放行 %d 笔 %+.2f）" % (n, sum(r["pnl"] for r in rows)))

    # ---------- 规则维度 ----------
    print("\n--- F. 规则维度（校准后平均 edge / 盈亏）---")
    print("%-16s %6s %10s %8s %10s" % ("规则", "笔数", "平均edge", "胜率", "净盈亏"))
    by_rule = {}
    for r in rows:
        by_rule.setdefault(r["reason"], []).append(r)
    for rule, seg in sorted(by_rule.items(), key=lambda kv: -sum(x["pnl"] for x in kv[1])):
        if len(seg) < 5:
            continue
        print("%-16s %6d %+9.3f %7.1f%% %+9.2f"
              % (rule.upper(), len(seg), sum(x["edge_cal"] for x in seg) / len(seg),
                 100.0 * sum(x["win"] for x in seg) / len(seg),
                 sum(x["pnl"] for x in seg)))

    print("\n--- G. 结论提示 ---")
    skew = sum(r["p_cal"] - r["p"] for r in rows) / n
    print("平均校准偏移 %+.4f（正=原模型偏低）；样本 %d 笔，分桶后每桶约 %d 笔"
          % (skew, n, n // 10))
    print("若 E 段中某阈值能同时提高胜率且保留盈亏不降，可作为闸门候选阈值。")


if __name__ == "__main__":
    main()
