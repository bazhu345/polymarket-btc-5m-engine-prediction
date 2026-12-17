# -*- coding: utf-8 -*-
"""DryX 公允定价看板：edge 分布 / fair_skip 计数 / P 校准 / 数据覆盖率。

用法：
  python fair_dashboard.py                 # 最近 1 天
  python fair_dashboard.py --days 3        # 最近 3 天
  python fair_dashboard.py --since 2026-12-12
  python fair_dashboard.py --csv edge_detail.csv
"""
import argparse
import csv
import glob
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
FEE = 0.05
EDGE_BUCKETS = [(-9, -0.02, "<-2c"), (-0.02, 0, "-2~0c"), (0, 0.01, "0~1c"),
                (0.01, 0.02, "1~2c"), (0.02, 0.03, "2~3c"), (0.03, 0.05, "3~5c"),
                (0.05, 9, ">=5c")]


def bar(n, total, width=22):
    if not total:
        return ""
    return "#" * max(0, round(n / total * width))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=1.0)
    ap.add_argument("--since", default="")
    ap.add_argument("--csv", default="")
    a = ap.parse_args()

    if a.since:
        t0 = datetime.strptime(a.since, "%Y-%m-%d").replace(tzinfo=BJ).timestamp()
    else:
        t0 = time.time() - a.days * 86400

    # 兼容实盘（bazhuai_live*）与纸面测试（bazhuai_dryx_*/bazhuai_paper*）两种日志命名
    files = []
    for pat in ("bazhuai_live*", "bazhuai_dryx*", "bazhuai_paper*"):
        files.extend(glob.glob(os.path.join(DATA, pat)))
    files = sorted(set(files))
    files = [f for f in files if os.path.getmtime(f) >= t0 - 3600]
    buys, skips, settle = {}, [], {}
    st_total = st_with_p = 0

    for f in files:
        for line in open(f, encoding="utf-8", errors="ignore"):
            if '"taker_buy"' not in line and '"dryx_fair_skip"' not in line \
                    and '"settle"' not in line and '"status"' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ev = r.get("event")
            ts = float(r.get("ts") or 0)
            if ev == "settle":
                s = r.get("slug") or ""
                if s and s not in settle:
                    settle[s] = r.get("winner")
            elif ev == "taker_buy":
                if ts < t0:
                    continue
                k = (r.get("slug"), round(ts, 2), r.get("side"), round(float(r.get("price") or 0), 4))
                buys.setdefault(k, r)
            elif ev == "dryx_fair_skip":
                if ts >= t0:
                    skips.append(r)
            elif ev == "status":
                if ts < t0:
                    continue
                st_total += 1
                if r.get("p_up") is not None:
                    st_with_p += 1

    rows = []
    for (slug, ts, side, price), r in buys.items():
        w = settle.get(slug)
        won = (side == w) if w in ("Up", "Down") else None
        sh = float(r.get("shares") or 0)
        fee = float(r.get("fee") or 0)
        pnl = None
        if won is not None:
            pnl = sh * (1 - price) - fee if won else -sh * price - fee
        rows.append(dict(ts=ts, slug=slug, side=side, price=price, mid=r.get("mid"),
                         p=r.get("p_side"), edge=r.get("edge"), won=won, pnl=pnl,
                         rule=(r.get("reason") or "?").replace("dryx_", "").upper()))
    rows.sort(key=lambda x: x["ts"])

    dt0 = datetime.fromtimestamp(t0, BJ).strftime("%m-%d %H:%M")
    dt1 = datetime.now(BJ).strftime("%m-%d %H:%M")
    print(f"=== DryX 公允定价看板  {dt0} ~ {dt1}  ({len(files)} 个日志文件) ===")
    print(f"成交 {len(rows)} 笔 | 盘口快照 {st_total:,} 条 | 含 p_up {st_with_p:,} 条 "
          f"({st_with_p / st_total * 100 if st_total else 0:.1f}%) | fair_skip {len(skips)} 次")

    has_edge = [x for x in rows if x["edge"] is not None]
    has_p = [x for x in rows if x["p"] is not None]
    settled = [x for x in rows if x["won"] is not None]
    print(f"edge 字段覆盖 {len(has_edge)}/{len(rows)} | p_side 覆盖 {len(has_p)}/{len(rows)} | "
          f"已结算 {len(settled)}/{len(rows)}")
    if not has_edge:
        print("\n[提示] 尚无 edge 字段：引擎需重启（DRYX_FAIR_ENABLED=1）后新成交才会写入。")

    # ---------- A. edge 分布 ----------
    print("\n--- A. edge 分布（P_side - ask - fee）---")
    print(f"{'区间':<8}{'笔数':>6}{'占比':>7}{'胜率':>8}{'净盈亏':>10}  {'':<22}")
    if has_edge:
        for lo, hi, lab in EDGE_BUCKETS:
            rs = [x for x in has_edge if lo <= x["edge"] < hi]
            if not rs:
                continue
            done = [x for x in rs if x["won"] is not None]
            wr = (sum(1 for x in done if x["won"]) / len(done) * 100) if done else float("nan")
            pn = sum(x["pnl"] for x in done) if done else 0.0
            print(f"{lab:<8}{len(rs):>6}{len(rs)/len(has_edge)*100:>6.0f}%"
                  f"{wr:>7.1f}%{pn:>+10.2f}  {bar(len(rs), len(has_edge))}")
        ne = sum(1 for x in has_edge if x["edge"] < 0)
        print(f"edge<0（买贵）占比 {ne/len(has_edge)*100:.1f}%  "
              f"{'⚠ 偏高，建议开启 DRYX_FAIR_EDGE_GATE=1' if ne/len(has_edge) > 0.5 else 'OK'}")

    # ---------- B. P 校准 ----------
    print("\n--- B. P_side 校准（预测 vs 实际）---")
    print(f"{'P 区间':<10}{'笔数':>6}{'平均P':>8}{'实际胜率':>9}{'优势':>9}{'净盈亏':>10}")
    if has_p:
        for lo in (0.50, 0.60, 0.70, 0.80, 0.90):
            rs = [x for x in has_p if lo <= x["p"] < lo + 0.10]
            if not rs:
                continue
            done = [x for x in rs if x["won"] is not None]
            ap = sum(x["p"] for x in rs) / len(rs)
            wr = (sum(1 for x in done if x["won"]) / len(done)) if done else float("nan")
            pn = sum(x["pnl"] for x in done) if done else 0.0
            print(f"{lo:.1f}-{lo+0.1:.1f}   {len(rs):>6}{ap:>8.3f}{wr*100:>8.1f}%"
                  f"{(wr - ap)*100:>+8.1f}pp{pn:>+10.2f}")
        print("  说明：优势为负=模型高估；系统性 > +5pp 通常意味着 σ 偏大或 strike 基差")
    else:
        print("  （暂无 p_side 数据）")

    # ---------- C. fair_skip 计数 ----------
    print("\n--- C. fair_skip 计数（闸门拦截）---")
    if skips:
        print(f"合计 {len(skips)} 次")
        byr = Counter((s.get("reason") or "?").replace("dryx_", "").upper() for s in skips)
        print("\n按规则：")
        for k, v in byr.most_common(12):
            print(f"  {k:<16}{v:>6}  {bar(v, len(skips))}")
        byh = Counter(datetime.fromtimestamp(float(s.get("ts") or 0), BJ).hour for s in skips)
        print("\n按小时：")
        for h in sorted(byh):
            print(f"  {h:02d}时  {byh[h]:>6}  {bar(byh[h], max(byh.values()))}")
        avg = sum(float(s.get("edge") or 0) for s in skips) / len(skips)
        print(f"\n被拦截单平均 edge {avg*100:+.1f}¢")
    else:
        print("  无（EDGE_GATE=0 时不会产生；开启后此处统计拦截量）")

    # ---------- D. 按规则 ----------
    print("\n--- D. 按规则（edge≥10 笔）---")
    print(f"{'规则':<14}{'笔数':>6}{'平均edge':>10}{'胜率':>8}{'净盈亏':>10}")
    byr = defaultdict(list)
    for x in has_edge:
        byr[x["rule"]].append(x)
    for rule, rs in sorted(byr.items(), key=lambda kv: -sum(x["pnl"] or 0 for x in kv[1])):
        if len(rs) < 10:
            continue
        done = [x for x in rs if x["won"] is not None]
        wr = (sum(1 for x in done if x["won"]) / len(done) * 100) if done else float("nan")
        print(f"{rule:<14}{len(rs):>6}{sum(x['edge'] for x in rs)/len(rs)*100:>+9.1f}c"
              f"{wr:>7.1f}%{sum(x['pnl'] or 0 for x in done):>+10.2f}")

    if a.csv:
        with open(a.csv, "w", newline="", encoding="utf-8-sig") as fh:
            wr = csv.writer(fh)
            wr.writerow(["时间", "规则", "方向", "成交价", "mid", "p_side", "edge", "结果", "盈亏"])
            for x in rows:
                wr.writerow([datetime.fromtimestamp(x["ts"], BJ).strftime("%Y-%m-%d %H:%M:%S"),
                             x["rule"], x["side"], x["price"], x["mid"], x["p"], x["edge"],
                             "" if x["won"] is None else ("赢" if x["won"] else "输"),
                             "" if x["pnl"] is None else round(x["pnl"], 4)])
        print(f"\n明细已导出: {a.csv}")


if __name__ == "__main__":
    main()
