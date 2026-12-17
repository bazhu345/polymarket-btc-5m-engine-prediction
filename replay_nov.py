"""用 2026-11 历史数据复现干跑过程，输出到看板读取的 run_dry.log 与 data/bazhuai_dry.jsonl。

历史 prices.csv 约 1 分钟采样，按 1 秒线性插值；bid=mid，taker ask=bid+0.01。
结算沿用真实 winner（覆盖最后一刻 mid），其余完全走 DryEngine 的 on_tick 流程。
"""
import logging
import os
import shutil
import time as real_time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("BACKTEST_START_DATE", "2026-11-01")
os.environ.setdefault("BACKTEST_END_DATE", "2026-11-30")

import backtest as bt  # noqa: E402
import config  # noqa: E402
import engine as engine_mod  # noqa: E402
from engine import DryEngine  # noqa: E402

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "run_dry.log"
ARCHIVE = config.DATA_DIR / "archive"
TPS = float(os.getenv("REPLAY_TPS", "2000"))          # 每秒回放 tick 数，0=不限速
STATUS_EVERY = float(os.getenv("REPLAY_STATUS_EVERY", "10"))  # 模拟秒
TAKER_PREMIUM = bt.TAKER_PREMIUM


class Clock:
    now = 0.0

    def time(self):
        return self.now

    def gmtime(self, ts=None):
        return real_time.gmtime(self.now if ts is None else ts)

    def localtime(self, ts=None):
        return real_time.localtime(self.now if ts is None else ts)

    def sleep(self, *a, **k):
        pass


clock = Clock()
engine_mod.time = clock  # 让引擎全部时间判断走模拟时钟


class ReplayEngine(DryEngine):
    """状态日志按模拟秒限流；结算改用真实 winner。"""

    winners = {}

    def _log_status(self, st, up_mid, dn_mid, elapsed):
        last = getattr(st, "_replay_last_log", None)
        if last is not None and clock.now - last < STATUS_EVERY:
            return
        st._replay_last_log = clock.now
        super()._log_status(st, up_mid, dn_mid, elapsed)

    def _settle(self, forced=False):
        st = self.state
        if st is not None:
            winner = self.winners.get(st.slug)
            if winner == "Up":
                st.up_mid = 1.0
            elif winner == "Down":
                st.up_mid = 0.0
        super()._settle(forced)


def archive_old_logs():
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for path in (LOG_PATH, config.LOG_PATH):
        if path.exists() and path.stat().st_size:
            target = ARCHIVE / f"{path.stem}_before_replay_{stamp}{path.suffix}"
            shutil.move(str(path), str(target))
            print(f"archived {path.name} -> {target}")


def setup_logging():
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    for handler in (logging.StreamHandler(),
                    logging.FileHandler(LOG_PATH, encoding="utf-8")):
        handler.setFormatter(fmt)
        root_logger.addHandler(handler)
    logging.getLogger("bazhuai.engine").handlers = []
    logging.getLogger("bazhuai.engine").propagate = True


def main():
    archive_old_logs()
    setup_logging()
    log = logging.getLogger("bazhuai.replay")

    markets, series = bt.load_history()
    rows = []
    for market in markets:
        path, source = bt.build_path(series[market["slug"]])
        if path is None:
            continue
        rows.append((market, path, source))
    log.info("replay %d markets · %s ~ %s · tps=%s",
             len(rows), bt.START_DATE, bt.END_DATE, TPS or "unlimited")

    winners = {m["slug"]: m["winner"] for m, _, _ in rows}
    ReplayEngine.winners = winners
    engine = ReplayEngine()
    feed = SimpleNamespace(market=None, books={})
    total_net = 0.0
    total_cost = 0.0
    settled = 0

    for index, (market, path, source) in enumerate(rows, 1):
        slug = market["slug"]
        start_ts, end_ts = market["start_ts"], market["end_ts"]
        tokens = {"Up": slug + "-U", "Down": slug + "-D"}
        feed.market = {"slug": slug, "tokens": tokens,
                       "start_ts": start_ts, "end_ts": end_ts}
        began = real_time.perf_counter()
        for elapsed, up_mid in path:
            clock.now = start_ts + elapsed
            down_mid = 1.0 - up_mid
            feed.books = {
                tokens["Up"]: {"bid": up_mid, "ask": min(0.999, up_mid + TAKER_PREMIUM),
                               "ts": clock.now},
                tokens["Down"]: {"bid": down_mid, "ask": min(0.999, down_mid + TAKER_PREMIUM),
                                 "ts": clock.now},
            }
            engine.on_tick(feed)
        st = engine.state
        if st is not None and st.settled and st.entered:
            settled += 1
            total_cost += st.cost
            win_sh = st.up_shares if winners[slug] == "Up" else st.down_shares
            total_net += win_sh - st.cost
        if TPS > 0:
            budget = len(path) / TPS
            used = real_time.perf_counter() - began
            if used < budget:
                real_time.sleep(budget - used)
        if index % 500 == 0 or index == len(rows):
            log.info("progress %d/%d · settled=%d · cost=%.0f · net=%.2f · roi=%.2f%%",
                     index, len(rows), settled, total_cost, total_net,
                     (total_net / total_cost * 100) if total_cost else 0.0)

    log.info("replay done · markets=%d · settled=%d · cost=%.2f · net=%.2f · roi=%.2f%%",
             len(rows), settled, total_cost, total_net,
             (total_net / total_cost * 100) if total_cost else 0.0)


if __name__ == "__main__":
    main()
