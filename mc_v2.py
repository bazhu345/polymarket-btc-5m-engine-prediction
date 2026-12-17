"""bazhuAi 规则推演：固定 0.25/0.10 反侧锁单 + 10% 网格 vs 现行 0.05 锁单 + 20% 网格。

入场口径沿用上一版 MC：市场前 60 秒内首次 edge>=0.10，首笔 10 股。
路径：每个采样段增量从同小时同方向历史分钟增量池重采样，段内插值成 5 秒子步。
"""
import argparse
import random
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "polymarket_straddle_mm"))
import mc_ladder as mc  # noqa: E402

ENTRY_SHARES = 10.0
ORDER_SHARES = 5.0
LOCK_OFFSET = 0.05
FIXED_LOCKS = (0.25, 0.10)
THETA = 0.90
RECOVERY_COOLDOWN = 30.0
SEED = 20261123


def simulate(price0, remaining, deltas, lead_is_up, n_paths, rng, variant):
    n_seg = len(remaining)
    drawn = rng.choice(deltas, size=(n_paths, n_seg))
    path = np.clip(price0 + np.cumsum(drawn, axis=1), 0.001, 0.999)
    coarse = np.concatenate([np.full((n_paths, 1), price0), path], axis=1)

    frac = np.linspace(0.0, 1.0, mc.SUBSTEPS_PER_SEG + 1)[1:]
    pieces = [np.full((n_paths, 1), price0)]
    for i in range(n_seg):
        start = coarse[:, i:i + 1]
        step = coarse[:, i + 1:i + 2] - start
        pieces.append(start + step * frac[None, :])
    a = np.concatenate(pieces, axis=1)
    n_steps = a.shape[1] - 1
    edges = np.concatenate([[0.0], np.asarray(remaining, dtype=float)])
    times = np.concatenate([
        np.linspace(edges[i], edges[i + 1], mc.SUBSTEPS_PER_SEG + 1)[1:]
        for i in range(n_seg)
    ])

    cost = np.full(n_paths, ENTRY_SHARES * price0)
    up_sh = np.full(n_paths, ENTRY_SHARES if lead_is_up else 0.0)
    down_sh = np.full(n_paths, 0.0 if lead_is_up else ENTRY_SHARES)
    base_up = np.full(n_paths, np.nan)
    base_dn = np.full(n_paths, np.nan)
    if lead_is_up:
        base_up[:] = price0
    else:
        base_dn[:] = price0
    reversal = np.zeros(n_paths, dtype=bool)
    rev_t = np.full(n_paths, np.nan, dtype=float)
    recovery = np.zeros(n_paths, dtype=bool)
    stopped = np.zeros(n_paths, dtype=bool)
    grid = np.zeros(n_paths, dtype=np.int32)

    limits = np.full((n_paths, mc.MAX_ORDERS), 1.0)
    is_up_order = np.zeros((n_paths, mc.MAX_ORDERS), dtype=bool)
    active = np.zeros((n_paths, mc.MAX_ORDERS), dtype=bool)
    ptr = np.zeros(n_paths, dtype=np.int32)

    if variant != "base":
        for k, px in enumerate(FIXED_LOCKS):
            limits[:, k] = px
            is_up_order[:, k] = not lead_is_up
            active[:, k] = True
        ptr[:] = len(FIXED_LOCKS)
    else:
        limits[:, 0] = max(0.01, round(1.0 - price0 - LOCK_OFFSET, 2))
        is_up_order[:, 0] = not lead_is_up
        active[:, 0] = True
        ptr[:] = 1

    def add_order(mask, side_up, limit):
        idx = ptr[mask]
        ok = idx < mc.MAX_ORDERS
        if not ok.any():
            return
        sel = np.where(mask)[0][ok]
        sel_idx = idx[ok]
        limits[sel, sel_idx] = limit[mask][ok]
        if isinstance(side_up, (bool, np.bool_)):
            is_up_order[sel, sel_idx] = bool(side_up)
        else:
            is_up_order[sel, sel_idx] = side_up[mask][ok]
        active[sel, sel_idx] = True
        ptr[sel] += 1

    def buy(mask, side_up, price):
        if not mask.any():
            return
        cost[mask] += ORDER_SHARES * price[mask]
        if isinstance(side_up, (bool, np.bool_)):
            if side_up:
                up_sh[mask] += ORDER_SHARES
            else:
                down_sh[mask] += ORDER_SHARES
        else:
            up_sh[mask] += ORDER_SHARES * side_up[mask]
            down_sh[mask] += ORDER_SHARES * ~side_up[mask]

    grid_pct = 0.20 if variant == "base" else 0.10
    rev_thr = round(price0 * 0.95, 2)

    for s in range(1, n_steps + 1):
        prev, cur = a[:, s - 1], a[:, s]
        t = float(times[s - 1])
        up_prev = prev if lead_is_up else 1.0 - prev
        up_cur = cur if lead_is_up else 1.0 - cur
        dn_prev, dn_cur = 1.0 - up_prev, 1.0 - up_cur
        up_low = np.minimum(up_prev, up_cur)
        dn_low = np.minimum(dn_prev, dn_cur)

        order_low = np.where(is_up_order, up_low[:, None], dn_low[:, None])
        filled = active & (order_low <= limits + 1e-12)
        if filled.any():
            cnt_up = (filled & is_up_order).sum(axis=1)
            cnt_dn = (filled & ~is_up_order).sum(axis=1)
            up_sh += ORDER_SHARES * cnt_up
            down_sh += ORDER_SHARES * cnt_dn
            cost += ORDER_SHARES * np.where(filled, limits, 0.0).sum(axis=1)
            active &= ~filled

        cond_rev = ~reversal & ~stopped & (cur <= rev_thr + 1e-12)
        if cond_rev.any():
            p_opp = 1.0 - cur
            if variant == "rev10" or variant.startswith("gap"):
                # 反转 taker 10 股
                cost[cond_rev] += 10.0 * p_opp[cond_rev]
                if lead_is_up:
                    down_sh[cond_rev] += 10.0
                    base_dn[cond_rev] = p_opp[cond_rev]
                else:
                    up_sh[cond_rev] += 10.0
                    base_up[cond_rev] = p_opp[cond_rev]
                if variant == "rev10":
                    # 现行：在首笔方向挂 0.25 / 0.10 固定锁单
                    add_order(cond_rev, lead_is_up, np.full(n_paths, 0.25))
                    add_order(cond_rev, lead_is_up, np.full(n_paths, 0.10))
                else:
                    # 改进：按实时差额 taker 补齐少的一侧
                    gap = np.abs(down_sh - up_sh)
                    m = cond_rev & (gap > 1e-9)
                    if m.any():
                        need_up = up_sh[m] < down_sh[m]
                        q = gap[m]
                        px = np.where(
                            need_up,
                            np.where(lead_is_up, cur[m], p_opp[m]),
                            np.where(lead_is_up, p_opp[m], cur[m]),
                        )
                        cost[m] += q * px
                        up_sh[m] += np.where(need_up, q, 0.0)
                        down_sh[m] += np.where(need_up, 0.0, q)
                        base_up[m] = np.where(need_up, px, base_up[m])
                        base_dn[m] = np.where(need_up, base_dn[m], px)
            else:
                buy(cond_rev, not lead_is_up, p_opp)
                if lead_is_up:
                    base_dn[cond_rev] = p_opp[cond_rev]
                else:
                    base_up[cond_rev] = p_opp[cond_rev]
                add_order(cond_rev, lead_is_up,
                          np.maximum(0.01, np.round(cur - LOCK_OFFSET, 2)))
            reversal[cond_rev] = True
            rev_t[cond_rev] = t

        lead_cur = up_cur if lead_is_up else dn_cur
        lead_base = base_up if lead_is_up else base_dn
        opp_cur = dn_cur if lead_is_up else up_cur
        opp_base = base_dn if lead_is_up else base_up

        if variant == "norev2":
            # 禁止二次反转：原方向只在反转前加仓，反转后不再回补
            thr = np.round(lead_base * (1.0 + grid_pct), 2)
            cond = ~stopped & ~reversal & (lead_cur >= thr - 1e-12)
            if cond.any():
                buy(cond, lead_is_up, lead_cur)
                if lead_is_up:
                    base_up[cond] = lead_cur[cond]
                else:
                    base_dn[cond] = lead_cur[cond]
                add_order(cond, not lead_is_up,
                          np.maximum(0.01, np.round(1.0 - lead_cur - LOCK_OFFSET, 2)))
                grid[cond] += 1

            # 反转侧必须先涨到首次建仓价 p0，之后按 +10% 加仓，锁单留 0.06
            thr = np.maximum(np.round(opp_base * (1.0 + grid_pct), 2), price0)
            cond = ~stopped & reversal & (~np.isnan(opp_base)) & (opp_cur >= thr - 1e-12)
            if cond.any():
                buy(cond, not lead_is_up, opp_cur)
                if lead_is_up:
                    base_dn[cond] = opp_cur[cond]
                else:
                    base_up[cond] = opp_cur[cond]
                add_order(cond, lead_is_up,
                          np.maximum(0.01, np.round(1.0 - opp_cur - 0.06, 2)))
                grid[cond] += 1
        else:
            recoverable = reversal & ~recovery
            if variant == "gap_cool":
                recoverable &= (t - rev_t >= RECOVERY_COOLDOWN - 1e-9)
            elif variant == "gap_cool10":
                recoverable &= (t - rev_t >= 10.0 - 1e-9)
            thr = np.where(recoverable, price0,
                           np.round(lead_base * (1.0 + grid_pct), 2))
            cond = ~stopped & (lead_cur >= thr - 1e-12)
            if cond.any():
                buy(cond, lead_is_up, lead_cur)
                if lead_is_up:
                    base_up[cond] = lead_cur[cond]
                else:
                    base_dn[cond] = lead_cur[cond]
                add_order(cond, not lead_is_up,
                          np.maximum(0.01, np.round(1.0 - lead_cur - LOCK_OFFSET, 2)))
                grid[cond] += 1
                recovery[cond & reversal] = True

            thr = np.round(opp_base * (1.0 + grid_pct), 2)
            cond = ~stopped & (~np.isnan(opp_base)) & (opp_cur >= thr - 1e-12)
            if cond.any():
                buy(cond, not lead_is_up, opp_cur)
                if lead_is_up:
                    base_dn[cond] = opp_cur[cond]
                else:
                    base_up[cond] = opp_cur[cond]
                add_order(cond, lead_is_up,
                          np.maximum(0.01, np.round(1.0 - opp_cur - LOCK_OFFSET, 2)))
                grid[cond] += 1

        cond_stop = ~stopped & (np.maximum(up_cur, dn_cur) >= THETA - 1e-12)
        if cond_stop.any():
            add_order(cond_stop, up_cur < dn_cur, np.full(n_paths, 0.05))
            stopped[cond_stop] = True

    final_up = a[:, -1] if lead_is_up else 1.0 - a[:, -1]
    win = final_up >= 0.5
    pnl = np.where(win, up_sh, down_sh) - cost
    return pnl, cost, grid, reversal, win


def summarize(name, pnl, cost, grid, reversal):
    wins = pnl[pnl > 0]
    losses = pnl[pnl <= 0]
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(losses.mean()) if len(losses) else 0.0
    ratio = avg_win / abs(avg_loss) if avg_loss else float("inf")
    print(f"\n=== {name} ===")
    print(f"路径数        {len(pnl):,}")
    print(f"平均盈亏      {pnl.mean():+.4f}")
    print(f"中位数        {np.median(pnl):+.4f}")
    print(f"胜率          {(pnl > 0).mean() * 100:.2f}%")
    print(f"平均盈利      {avg_win:+.4f}")
    print(f"平均亏损      {avg_loss:+.4f}")
    print(f"盈亏比        {ratio:.3f}")
    print(f"总盈利/总亏损 {wins.sum() / abs(losses.sum()):.3f}")
    print(f"P10 / P90     {np.percentile(pnl, 10):+.3f} / {np.percentile(pnl, 90):+.3f}")
    print(f"平均成本      {cost.mean():.3f}")
    print(f"平均网格次数  {grid.mean():.3f}")
    print(f"反转占比      {reversal.mean() * 100:.1f}%")
    return {"mean": float(pnl.mean()), "win": float((pnl > 0).mean()),
            "avg_win": avg_win, "avg_loss": avg_loss, "ratio": ratio,
            "p10": float(np.percentile(pnl, 10)),
            "p90": float(np.percentile(pnl, 90)),
            "cost": float(cost.mean())}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--markets", type=int, default=2500)
    parser.add_argument("--paths", type=int, default=800)
    args = parser.parse_args()

    sample_rng = random.Random(SEED)
    rng = np.random.default_rng(SEED)
    markets = mc.load_markets()
    sample = mc.stratified_sample(markets, args.markets, sample_rng)
    series, pool = mc.load_series(sample, markets)

    picks = []
    for slug in sample:
        pick = mc.pick_entry(series, slug)
        if pick is not None:
            picks.append((slug, pick))
    print(f"markets={len(markets):,} sampled={len(sample):,} "
          f"eligible={len(picks):,} paths/场={args.paths}")

    results = {}
    for variant, name in (("rev10", "现行：反转买10 + 固定0.25/0.10锁"),
                          ("gap", "改进：反转买10 + 差额补少侧"),
                          ("gap_cool", "改进：差额补少侧 + recovery 冷却30s"),
                          ("gap_cool10", "改进：差额补少侧 + recovery 冷却10s")):
        pnls, costs, grids, revs = [], [], [], []
        for slug, (side, _t0, price0, remaining) in picks:
            lead_is_up = side == "Up"
            deltas = pool[(markets[slug]["hour"], side)]
            if len(deltas) < 30:
                continue
            pnl, cost, grid, rev, _win = simulate(
                price0, remaining, np.asarray(deltas), lead_is_up,
                args.paths, rng, variant)
            pnls.append(pnl)
            costs.append(cost)
            grids.append(grid)
            revs.append(rev)
        pnl = np.concatenate(pnls)
        cost = np.concatenate(costs)
        grid = np.concatenate(grids)
        rev = np.concatenate(revs)
        results[name] = (np.concatenate(pnls), cost, grid, rev)
        summarize(name, pnl, cost, grid, rev)

    print("\n=== 对照 ===")
    print(f"{'规则':<30}{'均值':>9}{'胜率':>8}{'盈亏比':>8}{'P10':>8}{'P90':>8}{'成本':>8}")
    for name, (pnl, cost, _g, _r) in results.items():
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        ratio = wins.mean() / abs(losses.mean()) if len(losses) and losses.mean() else 0
        print(f"{name:<30}{pnl.mean():>+9.3f}{(pnl > 0).mean() * 100:>7.1f}%"
              f"{ratio:>8.2f}{np.percentile(pnl, 10):>+8.2f}"
              f"{np.percentile(pnl, 90):>+8.2f}{cost.mean():>8.2f}")


if __name__ == "__main__":
    main()
