"""用真实盘口（obs_book.csv，约 2s 快照）复现 2026-11-23 晚间市场，
并与同一批市场的 1 分钟插值回放对照，量化数据分辨率带来的偏差。
"""
import csv
import logging
import os
import statistics as st
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import config
import engine as engine_mod
from engine import DryEngine, MarketState

OBS_CSV = Path(os.getenv(
    "OBS_BOOK_CSV",
    r"C:\Users\Administrator\Documents\Trae-CN\temp_20261115_01\btc5_ohioai\runs\obs_book.csv"))
COARSE_STEP = 60          # 模拟 prices.csv 的分钟采样
TAKER_PREMIUM = 0.01      # 旧回放的合成半价差
NOISE_SIGMA = float(os.getenv("OBS_NOISE_SIGMA", "0"))
NOISE_RHO = float(os.getenv("OBS_NOISE_RHO", "0.90"))


class Clock:
    now = 0.0

    def time(self):
        return self.now


clock = Clock()
engine_mod.time = clock


class SilentEngine(DryEngine):
    def _log_status(self, *args, **kwargs):
        pass

    def _write(self, record):
        self.events.append(record)

    def __init__(self):
        super().__init__()
        self.events = []


def load_obs():
    markets = defaultdict(list)
    with open(OBS_CSV, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                off = float(row["off"])
                up_bid, up_ask = float(row["up_bid"]), float(row["up_ask"] or 0)
                dn_bid, dn_ask = float(row["down_bid"]), float(row["down_ask"] or 0)
            except (TypeError, ValueError, KeyError):
                continue
            if not (0 <= off <= 320):
                continue
            if up_ask <= 0:
                up_ask = min(0.999, up_bid + 0.01)
            if dn_ask <= 0:
                dn_ask = min(0.999, dn_bid + 0.01)
            markets[row["slug"]].append((off, up_bid, up_ask, dn_bid, dn_ask))
    picked = {}
    for slug, bars in markets.items():
        bars.sort()
        if bars[0][0] <= 20 and bars[-1][0] >= 275:
            picked[slug] = bars
    return picked


def run_market(bars, coarse, sigma=None, rho=None):
    import math
    import random
    sigma = NOISE_SIGMA if sigma is None else sigma
    rho = NOISE_RHO if rho is None else rho
    rng = random.Random(int(bars[0][0]))
    noise = 0.0
    engine = SilentEngine()
    st_obj = MarketState(slug="m", tokens={"Up": "U", "Down": "D"},
                         start_ts=0.0, end_ts=300.0)
    engine.state = st_obj

    if coarse:
        # 按 60s 采样 mid，再在 1s 粒度线性插值（等价旧回放口径）
        mids = [(off, (ub + ua) / 2) for off, ub, ua, _, _ in bars]
        samples = []
        for target in range(0, 301, COARSE_STEP):
            best = min(mids, key=lambda m: abs(m[0] - target))
            samples.append((target, best[1]))
        ticks = []
        for elapsed in range(0, 301, 1):
            left = max(s for s in samples if s[0] <= elapsed)
            right = min((s for s in samples if s[0] >= elapsed), default=left)
            if right[0] == left[0]:
                mid = left[1]
            else:
                mid = left[1] + (right[1] - left[1]) * (elapsed - left[0]) / (right[0] - left[0])
            mid = min(0.999, max(0.001, mid))
            ticks.append((float(elapsed), mid, min(0.999, mid + TAKER_PREMIUM), mid,
                          1 - mid, min(0.999, 1 - mid + TAKER_PREMIUM), 1 - mid))
    else:
        ticks = [(off, (ub + ua) / 2, ua, ub, (db + da) / 2, da, db)
                 for off, ub, ua, db, da in bars]

    feed = SimpleNamespace(market={"slug": "m", "tokens": {"Up": "U", "Down": "D"},
                                   "start_ts": 0.0, "end_ts": 300.0}, books={})
    for elapsed, up_mid, up_ask, up_bid, dn_mid, dn_ask, dn_bid in ticks:
        if coarse and sigma > 0:
            noise = rho * noise + math.sqrt(1 - rho ** 2) * rng.gauss(0, sigma)
            up_mid = min(0.999, max(0.001, up_mid + noise))
            up_bid = up_mid
            up_ask = min(0.999, up_mid + TAKER_PREMIUM)
            dn_mid = 1 - up_mid
            dn_bid = dn_mid
            dn_ask = min(0.999, dn_mid + TAKER_PREMIUM)
        clock.now = elapsed
        feed.books = {"U": {"bid": up_bid, "ask": up_ask, "ts": clock.now},
                      "D": {"bid": dn_bid, "ask": dn_ask, "ts": clock.now}}
        engine.on_tick(feed)
    last_mid = ticks[-1][1]
    clock.now = 301.0
    st_obj.up_mid = last_mid
    engine._settle()
    s = engine.state
    entries = [e for e in engine.events if e.get("event") == "taker_buy"
               and e.get("reason") == "entry"]
    return {
        "entered": s.entered,
        "entry_price": entries[0]["price"] if entries else None,
        "entry_elapsed": entries[0].get("elapsed_s") if entries else None,
        "reversal": s.reversal_done,
        "stopped": s.stopped,
        "cost": s.cost,
        "shares": s.up_shares + s.down_shares,
        "grid": s.grid_adds,
        "winner": "Up" if (s.up_mid or 0) >= 0.5 else "Down",
        "pnl": (s.up_shares if (s.up_mid or 0) >= 0.5 else s.down_shares) - s.cost,
    }


def summarize(name, rows):
    rows = [r for r in rows if r["entered"]]
    n = len(rows)
    if not n:
        return {"name": name, "n": 0}
    return {
        "name": name, "n": n,
        "win_rate": sum(1 for r in rows if r["pnl"] > 0) / n,
        "avg_entry": st.mean(r["entry_price"] for r in rows),
        "reversal_rate": sum(1 for r in rows if r["reversal"]) / n,
        "avg_cost": st.mean(r["cost"] for r in rows),
        "avg_shares": st.mean(r["shares"] for r in rows),
        "avg_grid": st.mean(r["grid"] for r in rows),
        "net": sum(r["pnl"] for r in rows),
        "roi": sum(r["pnl"] for r in rows) / sum(r["cost"] for r in rows),
    }


def main():
    logging.basicConfig(level=logging.WARNING)
    markets = load_obs()
    fine, coarse = [], []
    for slug, bars in markets.items():
        base = run_market(bars, coarse=False)
        base2 = run_market(bars, coarse=True)
        if base["entered"] and base2["entered"]:
            fine.append(base)
            coarse.append(base2)
    keys = ["n", "win_rate", "avg_entry", "reversal_rate", "avg_cost", "avg_shares",
            "avg_grid", "net", "roi"]
    print(f"markets with full coverage: {len(markets)} · comparable: {len(fine)}")
    for label, rows in (("fine(真实盘口~2s)", fine), ("coarse(1min插值)", coarse)):
        s = summarize(label, rows)
        print(s["name"], " ".join(f"{k}={s[k]:.4f}" if isinstance(s[k], float) else f"{k}={s[k]}"
                                  for k in keys))


if __name__ == "__main__":
    main()
