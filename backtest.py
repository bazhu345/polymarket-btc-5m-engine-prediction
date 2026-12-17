"""bazhuAi 当前 dry 规则的全量历史回放。

markets.csv 提供市场元数据与真实 winner；prices.csv 提供约 1 分钟采样价。
采样点间按 1 秒线性插值。历史价视为 bid，taker ask=bid+0.01；maker 买单
在后续 ask<=限价时成交。结果仅是分钟采样下的规则回放，不是真实逐笔回测。
"""
import bisect
import csv
import json
import logging
import math
import os
import random
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median

import config
from engine import DryEngine, MarketState

ROOT = Path(__file__).resolve().parent
HISTORY_DIR = ROOT.parent / "polymarket_straddle_mm" / "data" / "btc5m"
MARKETS_CSV = HISTORY_DIR / "markets.csv"
PRICES_CSV = HISTORY_DIR / "prices.csv"
OUT_DIR = ROOT / "data"
BJ = timezone(timedelta(hours=8))


def _parse_date(value, default):
    if not value:
        return default
    return datetime.strptime(value, "%Y-%m-%d").date()


START_DATE = _parse_date(os.getenv("BACKTEST_START_DATE", "2026-06-01"), None)
END_DATE = _parse_date(os.getenv("BACKTEST_END_DATE", ""), None)
OUT_STEM = (f"bazhuai_backtest_{START_DATE:%Y%m%d}_"
            f"{config.FIRST_SHARES:g}_{config.SHARES:g}"
            + (f"_{os.getenv('BACKTEST_TAG')}" if os.getenv("BACKTEST_TAG") else ""))
STEP_SECONDS = 1
MAX_INTERPOLATION_GAP = 120
TAKER_PREMIUM = float(os.getenv("BACKTEST_SPREAD_HALF", "0.01"))
ENTRY_SLIP = float(os.getenv("BACKTEST_ENTRY_SLIP", "0"))
NOISE_SIGMA = float(os.getenv("BACKTEST_NOISE_SIGMA", "0"))
NOISE_RHO = float(os.getenv("BACKTEST_NOISE_RHO", "0.90"))
MICRO_MODEL = {
    "spread_half": TAKER_PREMIUM,
    "entry_slip": ENTRY_SLIP,
    "noise_sigma": NOISE_SIGMA,
    "noise_rho": NOISE_RHO,
}

DETAIL_FIELDS = [
    "slug", "start_ts", "start_bj", "month", "hour", "winner", "entered",
    "entry_side", "entry_elapsed", "entry_price", "up_shares", "down_shares",
    "cost", "taker_fee", "payout", "pnl", "roi", "profitable", "grid_adds",
    "reversal", "stopped", "taker_orders", "maker_orders", "maker_fills",
    "gap_skips", "pending_locks", "path_source",
]


class ReplayEngine(DryEngine):
    """拦截引擎账本事件，避免污染 dry 的 JSONL。"""

    def __init__(self):
        self.events = []
        self.taker_fee = 0.0
        self.taker_notional = 0.0

    def _write(self, record):
        self.events.append(record)

    def _taker_buy(self, st, side, price, reason, elapsed, edge=None, size=None):
        before = st.up_shares if side == "Up" else st.down_shares
        super()._taker_buy(st, side, price, reason, elapsed, edge=edge,
                           size=size)
        after = st.up_shares if side == "Up" else st.down_shares
        shares = after - before
        self.taker_notional += shares * price
        self.taker_fee += shares * config.TAKER_FEE_RATE * price * (1.0 - price)


def load_history():
    markets = []
    with MARKETS_CSV.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["winner"] not in ("Up", "Down"):
                continue
            row["start_ts"] = int(row["start_ts"])
            row["end_ts"] = int(row["end_ts"])
            day = datetime.fromtimestamp(row["start_ts"], BJ).date()
            if START_DATE and day < START_DATE:
                continue
            if END_DATE and day > END_DATE:
                continue
            markets.append(row)
    markets.sort(key=lambda row: row["start_ts"])
    by_slug = {row["slug"]: row for row in markets}
    series = defaultdict(lambda: {"Up": [], "Down": []})
    with PRICES_CSV.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            market = by_slug.get(row["slug"])
            if market is None or row["side"] not in ("Up", "Down"):
                continue
            try:
                ts = int(row["ts"])
                price = float(row["price"])
            except (ValueError, KeyError):
                continue
            elapsed = ts - market["start_ts"]
            if -60 <= elapsed <= 360:
                series[row["slug"]][row["side"]].append((elapsed, price))
    return markets, series


def interpolate_path(points, source):
    """生成 0..300 秒 Up 价格；任一路径空洞超过 120 秒则剔除。"""
    samples = {}
    for elapsed, price in points:
        if 0.0 <= price <= 1.0:
            p_up = price if source == "Up" else 1.0 - price
            samples[elapsed] = min(0.999, max(0.001, p_up))
    times = sorted(samples)
    if len(times) < 2 or times[0] > 0 or times[-1] < 300:
        return None
    prices = [samples[t] for t in times]
    for left, right in zip(times, times[1:]):
        if right < 0 or left > 300:
            continue
        if right - left > MAX_INTERPOLATION_GAP:
            return None

    path = []
    for elapsed in range(0, 301, STEP_SECONDS):
        index = bisect.bisect_right(times, elapsed) - 1
        if index < 0:
            return None
        if times[index] == elapsed:
            price = prices[index]
        else:
            if index + 1 >= len(times):
                return None
            t0, t1 = times[index], times[index + 1]
            p0, p1 = prices[index], prices[index + 1]
            price = p0 + (p1 - p0) * (elapsed - t0) / (t1 - t0)
        path.append((elapsed, round(price, 6)))
    return path


def build_path(market_series):
    """优先使用 Up 原始采样；不完整时用 Down 的互补价格。"""
    for source in ("Up", "Down"):
        path = interpolate_path(market_series[source], source)
        if path is not None:
            return path, source
    return None, None


def replay_market(market, path, source):
    engine = ReplayEngine()
    st = MarketState(
        slug=market["slug"], tokens={}, start_ts=market["start_ts"],
        end_ts=market["end_ts"])
    engine.state = st
    rng = random.Random(zlib.crc32(market["slug"].encode()))
    noise = 0.0

    for elapsed, up_mid in path:
        if NOISE_SIGMA > 0:
            noise = NOISE_RHO * noise + math.sqrt(1 - NOISE_RHO ** 2) * rng.gauss(0, NOISE_SIGMA)
            up_mid = min(0.999, max(0.001, up_mid + noise))
        down_mid = 1.0 - up_mid
        up_bid, down_bid = up_mid, down_mid
        up_ask = min(0.999, up_mid + TAKER_PREMIUM)
        down_ask = min(0.999, down_mid + TAKER_PREMIUM)
        engine._fill_locks(st, up_ask, down_ask, elapsed)
        engine._reconcile_pairs(st, up_ask, down_ask, elapsed)
        if not st.entered:
            engine._try_entry(st, up_mid, up_bid,
                              min(0.999, up_ask + ENTRY_SLIP), down_bid,
                              min(0.999, down_ask + ENTRY_SLIP), elapsed)
        else:
            engine._advance(st, up_mid, down_mid, up_bid, up_ask,
                            down_bid, down_ask, elapsed)
        if st.settled:
            break

    events = engine.events
    takers = [event for event in events if event["event"] == "taker_buy"]
    fills = [event for event in events if event["event"] == "lock_fill"]
    fee = engine.taker_fee
    accounting_cost = engine.taker_notional
    accounting_cost += sum(event["shares"] * event["price"] for event in fills)
    accounting_cost += fee
    if abs(accounting_cost - st.cost) > 1e-6:
        raise AssertionError(f"成本不平: {st.slug} {accounting_cost} != {st.cost}")

    winner = market["winner"]
    forced = next((event for event in events
                   if event["event"] == "settle" and event.get("force_close")), None)
    if forced:
        payout = forced.get("proceeds", 0.0)
        pnl = forced["pnl"]
    else:
        payout = st.up_shares if winner == "Up" else st.down_shares
        pnl = payout - st.cost
    entry = next((event for event in takers if event["reason"] == "entry"), None)
    dt = datetime.fromtimestamp(market["start_ts"], BJ)
    return {
        "slug": st.slug,
        "start_ts": market["start_ts"],
        "start_bj": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "month": dt.strftime("%Y-%m"),
        "hour": dt.hour,
        "winner": winner,
        "entered": int(st.entered),
        "entry_side": st.lead or "",
        "entry_elapsed": entry["elapsed_s"] if entry else "",
        "entry_price": st.p0 if entry else "",
        "up_shares": round(st.up_shares, 6),
        "down_shares": round(st.down_shares, 6),
        "cost": round(st.cost, 6),
        "taker_fee": round(fee, 6),
        "payout": round(payout, 6),
        "pnl": round(pnl, 6),
        "roi": round(pnl / st.cost, 8) if st.cost else 0.0,
        "profitable": int(st.entered and pnl > 0),
        "grid_adds": st.grid_adds,
        "reversal": int(st.reversal_done),
        "stopped": int(st.stopped),
        "taker_orders": len(takers),
        "maker_orders": sum(event["event"] == "maker_lock" for event in events),
        "maker_fills": len(fills),
        "gap_skips": sum(event["event"] == "order_skip" for event in events),
        "pending_locks": len(st.locks),
        "path_source": source,
    }


def summarize(rows):
    traded = [row for row in rows if row["entered"]]
    pnls = [row["pnl"] for row in traded]
    wins = [pnl for pnl in pnls if pnl > 0]
    losses = [pnl for pnl in pnls if pnl <= 0]
    cost = sum(row["cost"] for row in traded)
    net = sum(pnls)
    equity = peak = max_drawdown = 0.0
    streak = longest_streak = 0
    for row in sorted(traded, key=lambda item: item["start_ts"]):
        equity += row["pnl"]
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
        if row["pnl"] < 0:
            streak += 1
            longest_streak = max(longest_streak, streak)
        else:
            streak = 0
    count = len(traded)
    return {
        "markets": len(rows),
        "entered": count,
        "no_entry": len(rows) - count,
        "entry_rate": count / len(rows) if rows else 0.0,
        "profitable": len(wins),
        "win_rate": len(wins) / count if count else 0.0,
        "cost": cost,
        "taker_fee": sum(row["taker_fee"] for row in traded),
        "payout": sum(row["payout"] for row in traded),
        "net_pnl": net,
        "net_roi": net / cost if cost else 0.0,
        "avg_pnl_per_market": net / len(rows) if rows else 0.0,
        "avg_pnl_per_entry": net / count if count else 0.0,
        "median_pnl": median(pnls) if pnls else 0.0,
        "avg_win": mean(wins) if wins else 0.0,
        "avg_loss": mean(losses) if losses else 0.0,
        "profit_factor": sum(wins) / abs(sum(losses)) if sum(losses) else None,
        "max_drawdown": max_drawdown,
        "longest_losing_streak": longest_streak,
        "reversal_rate": sum(row["reversal"] for row in traded) / count if count else 0.0,
        "stop_rate": sum(row["stopped"] for row in traded) / count if count else 0.0,
        "taker_orders": sum(row["taker_orders"] for row in traded),
        "maker_fills": sum(row["maker_fills"] for row in traded),
        "gap_skips": sum(row["gap_skips"] for row in traded),
    }


def entry_window(elapsed):
    if elapsed <= 15:
        return "00-15s"
    if elapsed <= 30:
        return "16-30s"
    if elapsed <= 45:
        return "31-45s"
    return "46-60s"


def write_csv(path, fieldnames, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def rounded(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {key: rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [rounded(item) for item in value]
    return value


def write_html_report(report, hourly_rows, monthly_rows, window_rows, path):
    """生成自包含 HTML 回测报表（无外部依赖）。"""
    cov = report["coverage"]
    ov = report["overall"]
    params = report["params"]

    def num(value, digits=2, sign=False):
        if value is None:
            return "—"
        return f"{value:+,.{digits}f}" if sign else f"{value:,.{digits}f}"

    def pct(value, digits=2, sign=False):
        if value is None:
            return "—"
        return f"{value * 100:+,.{digits}f}%" if sign else f"{value * 100:,.{digits}f}%"

    def cls(value):
        return "pos" if (value or 0) > 0 else ("neg" if (value or 0) < 0 else "")

    traded = [row for row in hourly_rows if row["entered"]]
    best = max(traded, key=lambda row: row["net_pnl"])
    worst = min(traded, key=lambda row: row["net_pnl"])
    best_roi = max(traded, key=lambda row: row["net_roi"])
    worst_roi = min(traded, key=lambda row: row["net_roi"])
    positive_hours = [row for row in traded if row["net_pnl"] > 0]

    max_abs = max((abs(row["net_pnl"]) for row in hourly_rows), default=1.0) or 1.0

    rows_html = []
    for row in hourly_rows:
        width = abs(row["net_pnl"]) / max_abs * 100
        rows_html.append(
            f"<tr><td>{row['hour']}</td><td>{row['entered']:,}</td>"
            f"<td>{pct(row['win_rate'])}</td>"
            f"<td class='{cls(row['net_pnl'])}'>{num(row['net_pnl'], 2, True)}</td>"
            f"<td class='{cls(row['net_roi'])}'>{pct(row['net_roi'], 2, True)}</td>"
            f"<td>{num(row['avg_pnl_per_entry'], 3, True)}</td>"
            f"<td class='barcell'><div class='bar {cls(row['net_pnl'])}' "
            f"style='width:{width:.1f}%'></div></td></tr>")
    hourly_html = "\n".join(rows_html)

    monthly_html = "\n".join(
        f"<tr><td>{row['month']}</td><td>{row['entered']:,}</td>"
        f"<td>{pct(row['win_rate'])}</td>"
        f"<td class='{cls(row['net_pnl'])}'>{num(row['net_pnl'], 0, True)}</td>"
        f"<td class='{cls(row['net_roi'])}'>{pct(row['net_roi'], 2, True)}</td>"
        f"<td>{num(row['max_drawdown'], 0)}</td>"
        f"</tr>" for row in monthly_rows)

    window_html = "\n".join(
        f"<tr><td>{row['entry_window']}</td><td>{row['entered']:,}</td>"
        f"<td>{pct(row['entry_rate'])}</td><td>{pct(row['win_rate'])}</td>"
        f"<td class='{cls(row['net_pnl'])}'>{num(row['net_pnl'], 0, True)}</td>"
        f"<td class='{cls(row['net_roi'])}'>{pct(row['net_roi'], 2, True)}</td>"
        f"</tr>" for row in window_rows)

    fee_share = (ov["taker_fee"] / ov["cost"] * 100) if ov["cost"] else 0.0
    conclusions = [
        f"区间内共回放 {ov['markets']:,} 个 BTC 5 分钟市场，入场 {ov['entered']:,} 个"
        f"（入场率 {pct(ov['entry_rate'])}），胜率 {pct(ov['win_rate'])}。",
        f"累计投入 {num(ov['cost'], 0)}，回收 {num(ov['payout'], 0)}，净盈亏 "
        f"{num(ov['net_pnl'], 0, True)}，净 ROI {pct(ov['net_roi'], 2, True)}；"
        f"taker 手续费 {num(ov['taker_fee'], 0)}（占成本 {fee_share:.1f}%）。",
        f"平均每场 {num(ov['avg_pnl_per_entry'], 3, True)}，中位数 "
        f"{num(ov['median_pnl'], 3, True)}，盈亏因子 {num(ov['profit_factor'], 3)}，"
        f"最大回撤 {num(ov['max_drawdown'], 0)}，最长连亏 {ov['longest_losing_streak']} 场。",
        f"24 个北京时段中有 {len(positive_hours)} 个净盈利；最佳时段 {best['hour']}"
        f"（{num(best['net_pnl'], 0, True)}，ROI {pct(best['net_roi'], 2, True)}），"
        f"最差时段 {worst['hour']}（{num(worst['net_pnl'], 0, True)}，"
        f"ROI {pct(worst['net_roi'], 2, True)}）。",
        f"按 ROI 排序：最优 {best_roi['hour']} {pct(best_roi['net_roi'], 2, True)}，"
        f"最差 {worst_roi['hour']} {pct(worst_roi['net_roi'], 2, True)}；"
        f"反转率 {pct(ov['reversal_rate'])}，触顶停手率 {pct(ov['stop_rate'])}。",
    ]
    conclusion_html = "\n".join(f"<li>{text}</li>" for text in conclusions)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>bazhuAi · BTC 5m 回测分析报表</title>
<style>
  :root {{
    --bg:#0b0f14; --panel:#121821; --line:#1f2937; --text:#e6edf3;
    --muted:#8b98a5; --pos:#2fbf71; --neg:#e05252; --accent:#4c8dff;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px 20px 56px; background:var(--bg); color:var(--text);
         font:14px/1.6 "Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:1080px; margin:0 auto; }}
  h1 {{ font-size:22px; margin:0 0 6px; }}
  .sub {{ color:var(--muted); font-size:13px; }}
  .grid {{ display:grid; gap:12px; margin:22px 0; }}
  .kpis {{ grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:10px;
           padding:14px 16px; }}
  .card .k {{ color:var(--muted); font-size:12px; }}
  .card .v {{ font-size:20px; font-weight:600; margin-top:4px;
              font-variant-numeric:tabular-nums; }}
  section {{ margin-top:28px; }}
  h2 {{ font-size:16px; margin:0 0 12px; padding-left:9px;
        border-left:3px solid var(--accent); }}
  table {{ width:100%; border-collapse:collapse; background:var(--panel);
           border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
  th, td {{ padding:8px 10px; text-align:right; font-variant-numeric:tabular-nums;
            white-space:nowrap; }}
  th:first-child, td:first-child {{ text-align:left; }}
  thead th {{ background:#18202b; color:var(--muted); font-weight:500;
              font-size:12px; letter-spacing:.03em; }}
  tbody tr + tr td {{ border-top:1px solid var(--line); }}
  td.pos {{ color:var(--pos); }} td.neg {{ color:var(--neg); }}
  .barcell {{ width:26%; min-width:120px; }}
  .bar {{ height:8px; border-radius:4px; background:var(--muted); opacity:.75; }}
  .bar.pos {{ background:var(--pos); }} .bar.neg {{ background:var(--neg); }}
  ul.concl {{ margin:0; padding-left:20px; }}
  ul.concl li {{ margin:6px 0; }}
  .note {{ color:var(--muted); font-size:12.5px; margin-top:10px; }}
  .params {{ display:flex; flex-wrap:wrap; gap:8px 18px; color:var(--muted);
             font-size:12.5px; }}
  code {{ background:#1b2430; padding:1px 5px; border-radius:4px; color:#cdd9e5; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>bazhuAi · BTC 5 分钟市场回测分析报表</h1>
  <div class="sub">数据区间（北京时间）：{cov['start_bj']} → {cov['end_bj']}　|　
    生成时间：{report['generated_bj'][:19]}　|　时区：UTC+8</div>

  <div class="grid kpis">
    <div class="card"><div class="k">回放市场</div>
      <div class="v">{ov['markets']:,}</div></div>
    <div class="card"><div class="k">入场 / 入场率</div>
      <div class="v">{ov['entered']:,} · {pct(ov['entry_rate'], 1)}</div></div>
    <div class="card"><div class="k">胜率</div>
      <div class="v">{pct(ov['win_rate'])}</div></div>
    <div class="card"><div class="k">净盈亏</div>
      <div class="v {cls(ov['net_pnl'])}">{num(ov['net_pnl'], 0, True)}</div></div>
    <div class="card"><div class="k">净 ROI</div>
      <div class="v {cls(ov['net_roi'])}">{pct(ov['net_roi'], 2, True)}</div></div>
    <div class="card"><div class="k">最大回撤</div>
      <div class="v">{num(ov['max_drawdown'], 0)}</div></div>
    <div class="card"><div class="k">盈亏因子</div>
      <div class="v">{num(ov['profit_factor'], 3)}</div></div>
    <div class="card"><div class="k">平均每场</div>
      <div class="v {cls(ov['avg_pnl_per_entry'])}">{num(ov['avg_pnl_per_entry'], 3, True)}</div></div>
  </div>

  <section>
    <h2>核心结论</h2>
    <div class="card"><ul class="concl">
{conclusion_html}
    </ul></div>
  </section>

  <section>
    <h2>北京时段统计（00–23 时）</h2>
    <table>
      <thead><tr><th>时段</th><th>入场场次</th><th>胜率</th><th>净盈亏</th>
        <th>ROI</th><th>平均每场</th><th>净盈亏分布</th></tr></thead>
      <tbody>
{hourly_html}
      </tbody>
    </table>
    <div class="note">净盈亏为「命中侧份数 − 累计成本」；taker 费按 0.05·p·(1−p)/份，maker 免费。</div>
  </section>

  <section>
    <h2>月度统计</h2>
    <table>
      <thead><tr><th>月份</th><th>入场场次</th><th>胜率</th><th>净盈亏</th>
        <th>ROI</th><th>最大回撤</th></tr></thead>
      <tbody>
{monthly_html}
      </tbody>
    </table>
  </section>

  <section>
    <h2>入场时点统计</h2>
    <table>
      <thead><tr><th>入场窗口</th><th>入场场次</th><th>占回放比</th><th>胜率</th>
        <th>净盈亏</th><th>ROI</th></tr></thead>
      <tbody>
{window_html}
      </tbody>
    </table>
  </section>

  <section>
    <h2>数据覆盖与口径</h2>
    <div class="card">
      <div class="params">
        <span>markets.csv：{cov['markets_csv']:,} 行</span>
        <span>成功回放：{cov['replayed']:,}</span>
        <span>剔除：{cov['excluded']:,}（{cov['exclusion_reasons']}）</span>
        <span>路径来源：{cov['path_sources']}</span>
        <span>步长：{params['step_seconds']}s</span>
        <span>采样：{params['source_sampling']}</span>
        <span>首笔：{params['first_shares']:g} 股</span>
        <span>加仓：{params['order_shares']:g} 股</span>
        <span>反转对冲：{params['reversal_shares']:g} 股</span>
        <span>edge_min：{config.EDGE_MIN:g}</span>
        <span>入场上限：{config.MAX_ENTRY_ELAPSED}s</span>
      </div>
      <div class="note">taker 以采样价为 bid、ask=bid+0.01 视为全部成交；maker 锁单在后续插值 ask≤限价时成交；
        结算使用 markets.csv 的真实 winner。该结果是分钟采样下的规则回放，非逐笔撮合回测。</div>
    </div>
  </section>
</div>
</body>
</html>
"""
    path.write_text(html, encoding="utf-8")


def main():
    logging.getLogger("bazhuai.engine").setLevel(logging.ERROR)
    markets, series = load_history()
    rows = []
    exclusions = Counter()
    sources = Counter()
    for market in markets:
        market_series = series.get(market["slug"])
        if not market_series:
            exclusions["no_price_rows"] += 1
            continue
        path, source = build_path(market_series)
        if path is None:
            exclusions["incomplete_or_gap_over_120s"] += 1
            continue
        sources[source] += 1
        rows.append(replay_market(market, path, source))

    hourly = defaultdict(list)
    monthly = defaultdict(list)
    windows = defaultdict(list)
    for row in rows:
        hourly[row["hour"]].append(row)
        monthly[row["month"]].append(row)
        if row["entered"]:
            windows[entry_window(row["entry_elapsed"])].append(row)

    hourly_rows = []
    for hour in range(24):
        hourly_rows.append({"hour": f"{hour:02d}:00-{(hour + 1) % 24:02d}:00",
                            **summarize(hourly[hour])})
    monthly_rows = [{"month": month, **summarize(monthly[month])}
                    for month in sorted(monthly)]
    window_rows = [{"entry_window": window, **summarize(windows[window])}
                   for window in ("00-15s", "16-30s", "31-45s", "46-60s")]

    report = {
        "generated_bj": datetime.now(BJ).isoformat(),
        "params": {
            "strategy": "bazhuAi 当前 DryEngine",
            "step_seconds": STEP_SECONDS,
            "source_sampling": "约 1 分钟，段内线性插值",
            "max_interpolation_gap_seconds": MAX_INTERPOLATION_GAP,
            "taker_fill": "采样价作为 bid，ask=bid+0.01，全部成交",
            "maker_fill": "后续插值点的 ask<=买单限价，全部成交， maker 费=0",
            "settlement": "markets.csv 的真实 winner；命中侧股数×1-累计成本",
            "timezone": "Asia/Shanghai (UTC+8)",
            "first_shares": config.FIRST_SHARES,
            "order_shares": config.SHARES,
            "reversal_shares": config.REVERSAL_SHARES,
            "min_order_shares": config.MIN_ORDER_SHARES,
            "min_order_notional": config.MIN_ORDER_NOTIONAL,
            "low_price_threshold": config.LOW_PRICE_THRESHOLD,
        },
        "coverage": {
            "requested_start_bj": START_DATE.isoformat() if START_DATE else None,
            "requested_end_bj": END_DATE.isoformat() if END_DATE else "latest",
            "markets_csv": len(markets),
            "replayed": len(rows),
            "excluded": sum(exclusions.values()),
            "exclusion_reasons": dict(exclusions),
            "path_sources": dict(sources),
            "start_bj": rows[0]["start_bj"] if rows else None,
            "end_bj": rows[-1]["start_bj"] if rows else None,
        },
        "overall": summarize(rows),
        "entry_windows": {row["entry_window"]: row for row in window_rows},
    }

    write_csv(OUT_DIR / f"{OUT_STEM}_markets.csv", DETAIL_FIELDS, rows)
    stats_fields = ["markets", "entered", "no_entry", "entry_rate", "profitable",
                    "win_rate", "cost", "taker_fee", "payout", "net_pnl",
                    "net_roi", "avg_pnl_per_market", "avg_pnl_per_entry",
                    "median_pnl", "avg_win", "avg_loss", "profit_factor",
                    "max_drawdown", "longest_losing_streak", "reversal_rate",
                    "stop_rate", "taker_orders", "maker_fills", "gap_skips"]
    write_csv(OUT_DIR / f"{OUT_STEM}_hourly.csv",
              ["hour"] + stats_fields, hourly_rows)
    write_csv(OUT_DIR / f"{OUT_STEM}_monthly.csv",
              ["month"] + stats_fields, monthly_rows)
    with (OUT_DIR / f"{OUT_STEM}_summary.json").open("w", encoding="utf-8") as handle:
        json.dump(rounded(report), handle, ensure_ascii=False, indent=2)
    write_html_report(report, hourly_rows, monthly_rows, window_rows,
                      OUT_DIR / f"{OUT_STEM}_report.html")

    print(json.dumps(rounded({"coverage": report["coverage"],
                              "overall": report["overall"],
                              "entry_windows": report["entry_windows"]}),
                     ensure_ascii=False, indent=2))
    print("\n北京时段：")
    for row in hourly_rows:
        print(f"{row['hour']}  场次={row['entered']:4d}  "
              f"胜率={row['win_rate'] * 100:6.2f}%  "
              f"净盈亏={row['net_pnl']:+10.2f}  ROI={row['net_roi'] * 100:+7.2f}%")


if __name__ == "__main__":
    main()
