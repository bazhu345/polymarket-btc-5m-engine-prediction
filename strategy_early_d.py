"""EARLY-D 实盘策略：开盘 edge≥0.2，60s 同向确认，入场 ask≤0.85，跳过北京 08-12。

回测口径（1 秒 status，2026-11-29 ~ 12-05）
- 首条 status：|up_mid − 0.5| ≥ 0.20，记下领先方 lead。
- elapsed ≥ 60s：lead 仍领先且 mid ≥ 0.55，且 ask ≤ 0.85 → 以 ask 买入 lead，持有到结算。
- 北京开盘时间 08:00-11:59 的市场跳过。
- 一市场一笔，不补仓、不对冲。
- 回测：56 笔，胜率 78.6%，净 +$2.14（每份），ROI 5.10%，最大 2 连输。
  注意：加入 ask≤0.85 后胜率低于 80%，但盈亏平衡胜率从 82.0% 降到 74.5%，
  实际胜率高出平衡线 4.1 个百分点，ROI 高于 C 方案。

运行
    # 纸面（默认，不真实下单）
    python -u strategy_early_d.py --mode paper

    # 实盘（三重确认 + 主引擎不得同时在跑）
    $env:BAZHU_LIVE_CONFIRM="1"
    $env:POLYMARKET_ENABLE_LIVE="1"
    python -u strategy_early_d.py --mode live

安全
- 实盘复用 pmclient / live_exec 的三重确认，缺一不可。
- 默认每日亏损 $20 停机、每日最多 30 笔、每笔 5 份；均可用参数覆盖。
- 若 data/engine.pid 显示主 live 引擎在跑，默认拒绝并发启动，避免重复下单。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
logging.raiseExceptions = False

import config
import pmclient
from feed import MarketFeed
from live_exec import LiveExec, PaperExec

BJ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
JSONL_PATH = DATA_DIR / "early_d.jsonl"
RISK_PATH = DATA_DIR / "early_d_risk.json"
PID_PATH = DATA_DIR / "early_d.pid"
MAIN_PID_PATH = DATA_DIR / "engine.pid"

# ---------------- 策略参数 ----------------
E_START = 0.20          # 开盘 |up_mid-0.5| 下限
T_CONFIRM = 60.0        # 60s 确认
ENTRY_DEADLINE = 65.0   # 60~65s 内遇到有效盘口就下单，超过则放弃
M_CONFIRM = 0.55        # 确认时领先方 mid 下限
ASK_MAX = 0.85          # D 方案：入场 ask 上限
WARMUP_MAX = 5.0        # 开盘后超过 5s 才接入 → 本场只观察
SKIP_SESSION = (8, 12)  # 北京 08:00-11:59 跳过

log = logging.getLogger("bazhuai.earlyd")


def _jwrite(rec: dict):
    try:
        rec.setdefault("ts", round(time.time(), 3))
        with open(JSONL_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x100000, False, pid)
    if not handle:
        return False
    code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    return code.value == 259


def _claim_pid(mode: str):
    if PID_PATH.exists():
        try:
            info = json.loads(PID_PATH.read_text(encoding="utf-8"))
            pid = int(info.get("pid", 0))
            if _pid_alive(pid):
                raise SystemExit(f"EARLY-D 已在运行 pid={pid} mode={info.get('mode')}，拒绝重复启动")
        except (json.JSONDecodeError, ValueError):
            pass
    PID_PATH.write_text(json.dumps({"pid": os.getpid(), "mode": mode,
                                    "started_at": int(time.time())}), encoding="utf-8")


def _release_pid():
    try:
        if PID_PATH.exists():
            info = json.loads(PID_PATH.read_text(encoding="utf-8"))
            if int(info.get("pid", 0)) == os.getpid():
                PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass


class RiskGuard:
    """按北京自然日统计已实现盈亏；达到亏损限额或笔数上限即停止开仓。"""

    def __init__(self, limit_usd: float, max_trades: int):
        self.limit_usd = float(limit_usd)
        self.max_trades = int(max_trades)
        self.state = self._load()

    @staticmethod
    def _today() -> str:
        return datetime.now(BJ).strftime("%Y-%m-%d")

    def _load(self) -> dict:
        today = self._today()
        default = {"date": today, "pnl": 0.0, "trades": 0, "tripped": False}
        try:
            if RISK_PATH.exists():
                raw = json.loads(RISK_PATH.read_text(encoding="utf-8-sig"))
                if raw.get("date") == today:
                    default.update({k: raw.get(k, default[k]) for k in default})
        except Exception:
            pass
        return default

    def _save(self):
        try:
            RISK_PATH.write_text(json.dumps(self.state, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        except OSError:
            pass

    def roll(self):
        if self.state.get("date") != self._today():
            log.info("EARLY-D 风控跨日清零: %s -> %s", self.state.get("date"), self._today())
            self.state = {"date": self._today(), "pnl": 0.0, "trades": 0, "tripped": False}
            self._save()

    def allow(self) -> bool:
        self.roll()
        return not self.state.get("tripped") and int(self.state.get("trades", 0)) < self.max_trades

    def record_trade(self):
        self.state["trades"] = int(self.state.get("trades", 0)) + 1
        self._save()

    def record_pnl(self, pnl: float):
        self.roll()
        self.state["pnl"] = round(float(self.state.get("pnl", 0.0)) + float(pnl), 6)
        if not self.state.get("tripped") and self.state["pnl"] <= -self.limit_usd + 1e-9:
            self.state["tripped"] = True
            log.critical("EARLY-D ⛔ 停手：今日已实现 %.2f ≤ -%.2f", self.state["pnl"], self.limit_usd)
            _jwrite({"event": "risk_trip", "pnl": self.state["pnl"], "limit": self.limit_usd})
        self._save()


@dataclass
class St:
    slug: str
    tokens: dict
    start_ts: float
    end_ts: float
    first_mid: float | None = None
    first_side: str | None = None
    first_edge: float = 0.0
    skip_session: bool = False
    warmup_skip: bool = False
    evaluated: bool = False
    entered: bool = False
    settled: bool = False
    side: str | None = None
    entry_price: float = 0.0
    shares: float = 0.0
    cost: float = 0.0
    last_up_mid: float | None = None
    last_status_sec: int = -1


class EarlyDEngine:
    def __init__(self, executor, shares: float, risk: RiskGuard, ask_max: float = ASK_MAX):
        self.exec = executor
        self.shares = float(shares)
        self.risk = risk
        self.ask_max = float(ask_max)
        self.state: St | None = None

    # ---------- 换市场 ----------
    def _open_market(self, feed):
        market = feed.market
        old = self.state
        if old and not old.settled:
            self._settle(forced=True)
        self.state = St(slug=market["slug"], tokens=market["tokens"],
                        start_ts=float(market["start_ts"]), end_ts=float(market["end_ts"]))
        hour = datetime.fromtimestamp(self.state.start_ts, BJ).hour
        self.state.skip_session = SKIP_SESSION[0] <= hour < SKIP_SESSION[1]
        log.info("EARLY-D 新市场 %s · 北京 %02d:%02d · %s",
                 self.state.slug, hour, datetime.fromtimestamp(self.state.start_ts, BJ).minute,
                 "跳过(08-12)" if self.state.skip_session else "可交易")
        _jwrite({"event": "market_open", "slug": self.state.slug,
                 "start_bj": datetime.fromtimestamp(self.state.start_ts, BJ).strftime("%Y-%m-%d %H:%M"),
                 "skip_session": self.state.skip_session})

    # ---------- 主循环 ----------
    def on_tick(self, feed):
        market = feed.market
        if not market:
            return
        if self.exec is not None:
            update_books = getattr(self.exec, "update_books", None)
            if update_books is not None:
                update_books(feed.books)

        if self.state is None or self.state.slug != market["slug"]:
            self._open_market(feed)
        st = self.state
        if st is None or st.settled:
            return

        now = time.time()
        # 收盘先结算：即使盘口已经 stale，也用最后已知 mid 估胜负
        if now >= st.end_ts:
            self._settle()
            return
        up_book = feed.books.get(st.tokens["Up"]) or {}
        dn_book = feed.books.get(st.tokens["Down"]) or {}
        if now - float(up_book.get("ts") or 0) > config.STALE_SECONDS:
            return
        if now - float(dn_book.get("ts") or 0) > config.STALE_SECONDS:
            return
        up_bid, up_ask = up_book.get("bid"), up_book.get("ask")
        dn_bid, dn_ask = dn_book.get("bid"), dn_book.get("ask")
        if None in (up_bid, up_ask, dn_bid, dn_ask):
            return

        up_mid = (float(up_bid) + float(up_ask)) / 2
        dn_mid = (float(dn_bid) + float(dn_ask)) / 2
        st.last_up_mid = up_mid
        elapsed = now - st.start_ts

        # 每秒一条 status，便于事后复盘
        sec = int(elapsed)
        if sec != st.last_status_sec and 0 <= sec <= 320:
            st.last_status_sec = sec
            _jwrite({"event": "status", "slug": st.slug, "elapsed_s": sec,
                     "up": round(up_mid, 4), "down": round(dn_mid, 4),
                     "up_ask": round(float(up_ask), 4), "down_ask": round(float(dn_ask), 4),
                     "first_edge": round(st.first_edge, 4),
                     "skip_session": st.skip_session, "entered": st.entered})

        # 收盘：先结算
        if now >= st.end_ts:
            self._settle()
            return

        # 开盘快照：只允许开盘 5s 内接入
        if st.first_mid is None:
            if elapsed <= WARMUP_MAX:
                st.first_mid = up_mid
                st.first_side = "Up" if up_mid > 0.5 else "Down"
                st.first_edge = abs(up_mid - 0.5)
                _jwrite({"event": "opening", "slug": st.slug,
                         "up": round(up_mid, 4), "down": round(dn_mid, 4),
                         "lead": st.first_side, "edge": round(st.first_edge, 4),
                         "elapsed_s": round(elapsed, 2)})
                log.info("EARLY-D 开盘 %s lead=%s edge=%.3f (%.1fs)",
                         st.slug, st.first_side, st.first_edge, elapsed)
            elif elapsed > WARMUP_MAX:
                st.warmup_skip = True
                log.warning("EARLY-D 启动保护 %s · 开盘 %.1fs 才接入，本场只观察",
                            st.slug, elapsed)
                _jwrite({"event": "warmup_skip", "slug": st.slug,
                         "elapsed_s": round(elapsed, 2)})

        # 60s 确认：只评估一次；盘口缺失时可在 60~65s 重试
        if (not st.entered and not st.evaluated and not st.skip_session
                and not st.warmup_skip and st.first_mid is not None
                and elapsed >= T_CONFIRM):
            if elapsed > ENTRY_DEADLINE:
                st.evaluated = True
                _jwrite({"event": "skip", "slug": st.slug, "reason": "entry_deadline",
                         "elapsed_s": round(elapsed, 2)})
                return
            side = st.first_side
            mid = up_mid if side == "Up" else dn_mid
            ask = float(up_ask) if side == "Up" else float(dn_ask)
            if st.first_edge + 1e-9 < E_START:
                st.evaluated = True
                _jwrite({"event": "skip", "slug": st.slug, "reason": "edge_lt_0.2",
                         "edge": round(st.first_edge, 4)})
                return
            if mid + 1e-9 < M_CONFIRM:
                st.evaluated = True
                _jwrite({"event": "skip", "slug": st.slug, "reason": "mid_lt_0.55",
                         "side": side, "mid": round(mid, 4), "elapsed_s": round(elapsed, 2)})
                log.info("EARLY-D 跳过 %s · 60s mid=%.3f < 0.55", st.slug, mid)
                return
            if ask <= 0 or ask > self.ask_max + 1e-9:
                _jwrite({"event": "skip", "slug": st.slug, "reason": "ask_gt_max",
                         "ask": round(ask, 4), "ask_max": self.ask_max,
                         "elapsed_s": round(elapsed, 2)})
                st.evaluated = True
                return
            if not self.risk.allow():
                st.evaluated = True
                _jwrite({"event": "skip", "slug": st.slug, "reason": "risk_block",
                         "pnl": self.risk.state.get("pnl"), "trades": self.risk.state.get("trades")})
                log.warning("EARLY-D 风控阻止开仓 · pnl=%.2f trades=%s",
                            self.risk.state.get("pnl", 0), self.risk.state.get("trades"))
                return

            _jwrite({"event": "entry_signal", "slug": st.slug, "side": side,
                     "mid": round(mid, 4), "ask": round(ask, 4),
                     "edge_open": round(st.first_edge, 4), "elapsed_s": round(elapsed, 2)})
            slip = min(config.LIVE_SLIPPAGE, max(0.0, self.ask_max - ask))
            fill = self.exec.buy_taker(st.tokens[side], side, ask, self.shares,
                                       slip, "early_d")
            _jwrite({"event": "order_fill" if fill.ok else "order_reject",
                     "slug": st.slug, "side": side, "ask": round(ask, 4),
                     "want_shares": self.shares, "price": round(fill.price, 4),
                     "shares": round(fill.shares, 4), "notional": round(fill.notional, 4),
                     "fee": round(fill.fee, 4), "order_id": fill.order_id,
                     "status": fill.status, "error": fill.error,
                     "elapsed_s": round(elapsed, 2)})
            if not fill.ok:
                log.error("EARLY-D 下单失败 %s %s @%.3f · %s", st.slug, side, ask,
                          fill.error or fill.status)
                return  # 60~65s 内继续重试
            st.entered = True
            st.evaluated = True
            st.side = side
            st.entry_price = float(fill.price)
            st.shares = float(fill.shares)
            st.cost = float(fill.notional) + float(fill.fee)
            self.risk.record_trade()
            log.warning("EARLY-D ✅ BUY %s %s @%.3f x%.2f cost=$%.2f (edge=%.3f)",
                        st.slug, side, st.entry_price, st.shares, st.cost, st.first_edge)

    # ---------- 结算 ----------
    def _settle(self, forced: bool = False):
        st = self.state
        if st is None or st.settled:
            return
        if st.shares > 0 and st.side:
            winner = "Up" if (st.last_up_mid if st.last_up_mid is not None else 0.5) >= 0.5 else "Down"
            payout = st.shares if st.side == winner else 0.0
            pnl = payout - st.cost
            self.risk.record_pnl(pnl)
            _jwrite({"event": "settle", "slug": st.slug, "winner": winner,
                     "side": st.side, "entry_price": round(st.entry_price, 4),
                     "shares": round(st.shares, 4), "cost": round(st.cost, 4),
                     "payout": round(payout, 4), "pnl": round(pnl, 4),
                     "forced": forced, "live": not config.DRY_RUN})
            log.info("EARLY-D SETTLE %s winner=%s side=%s pnl=%+.3f",
                     st.slug, winner, st.side, pnl)
        st.settled = True


def _setup_log(mode: str):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    try:
        fh = logging.FileHandler(DATA_DIR / "early_d_engine.log", mode="a", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(fh)
    except OSError:
        pass


def _check_main_engine(mode: str):
    """主 live 引擎在跑时默认拒绝并发，避免同一市场重复下单。"""
    if mode != "live" or not MAIN_PID_PATH.exists():
        return
    try:
        info = json.loads(MAIN_PID_PATH.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0))
        if _pid_alive(pid) and info.get("mode") == "live":
            if os.getenv("EARLY_D_ALLOW_CONCURRENT") != "1":
                raise SystemExit(
                    f"检测到主 live 引擎在运行 (pid={pid})。并发会重复下单；"
                    "请先停止主引擎，或设置 EARLY_D_ALLOW_CONCURRENT=1 强制继续。")
            log.warning("EARLY-D ⚠ 主 live 引擎也在运行，按 EARLY_D_ALLOW_CONCURRENT=1 继续")
    except (json.JSONDecodeError, ValueError):
        pass


async def main(args):
    mode = args.mode
    _setup_log(mode)
    _check_main_engine(mode)

    if mode == "live":
        confirm = os.getenv("BAZHU_LIVE_CONFIRM") == "1"
        live_env = os.getenv("POLYMARKET_ENABLE_LIVE") == "1"
        ready, why = pmclient.live_ready()
        if not (confirm and live_env and ready):
            raise SystemExit(
                "实盘三重确认未通过：\n"
                f"  BAZHU_LIVE_CONFIRM={'1' if confirm else '未设置'}\n"
                f"  POLYMARKET_ENABLE_LIVE={'1' if live_env else '未设置'}\n"
                f"  环境：{why}")
        config.DRY_RUN = False
        executor = LiveExec()
        bal = executor.balance()
        if bal <= 0:
            raise SystemExit(f"USDC 余额不可用（{bal:.2f}），拒绝启动")
        log.warning("=" * 60)
        log.warning("EARLY-D LIVE · 真实下单 · shares=%.1f · ask≤%.2f · 日亏限额=$%.2f · 日笔数上限=%d",
                    args.shares, args.ask_max, args.daily_limit, args.max_trades)
        log.warning("规则：开盘 edge≥0.20 · 60s 同向 mid≥0.55 · ask≤%.2f · 跳过北京 08-12 · 一市场一笔",
                    args.ask_max)
        log.warning("余额=$%.2f", bal)
        log.warning("=" * 60)
    else:
        config.DRY_RUN = True
        executor = PaperExec()
        log.warning("EARLY-D PAPER · 纸面撮合 · shares=%.1f · ask≤%.2f · 日亏限额=$%.2f · 日笔数上限=%d",
                    args.shares, args.ask_max, args.daily_limit, args.max_trades)

    risk = RiskGuard(args.daily_limit, args.max_trades)
    engine = EarlyDEngine(executor, args.shares, risk, args.ask_max)
    feed = MarketFeed()
    await feed.start()
    last_discover = time.monotonic()
    try:
        while True:
            interval = config.REDISCOVER_SECONDS if feed.market else 2.0
            if feed.market:
                remain = float(feed.market.get("end_ts") or 0) - time.time()
                if remain <= config.REDISCOVER_FAST_SECONDS:
                    interval = min(interval, 1.0)
            if time.monotonic() - last_discover >= interval:
                await feed.refresh_market()
                await feed.refresh_stale()
                last_discover = time.monotonic()
            engine.on_tick(feed)
            await asyncio.sleep(config.TICK_SECONDS)
    finally:
        await feed.close()
        if engine.state and engine.state.shares > 0 and not engine.state.settled:
            log.warning("EARLY-D 退出时仍有未结算持仓 %s %s x%.2f，链上头寸会在市场结束后自动结算",
                        engine.state.slug, engine.state.side, engine.state.shares)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EARLY-D live/paper strategy")
    parser.add_argument("--mode", choices=["paper", "live"], default="paper")
    parser.add_argument("--shares", type=float,
                        default=float(os.getenv("EARLY_D_SHARES", "5")))
    parser.add_argument("--daily-limit", type=float,
                        default=float(os.getenv("EARLY_D_DAILY_LIMIT", "20")))
    parser.add_argument("--max-trades", type=int,
                        default=int(os.getenv("EARLY_D_MAX_TRADES", "30")))
    parser.add_argument("--ask-max", type=float,
                        default=float(os.getenv("EARLY_D_ASK_MAX", str(ASK_MAX))))
    args = parser.parse_args()
    _claim_pid(args.mode)
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
    except BaseException:
        log.exception("EARLY-D fatal")
        raise
    finally:
        _release_pid()
