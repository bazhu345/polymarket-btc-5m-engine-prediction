# -*- coding: utf-8 -*-
"""BTC/USDT 独立采集进程：数据源与采样节奏对齐 E:/btc5m/price-panel.html。

设计要点：
- 与交易引擎完全隔离：本进程崩溃/断网不影响实盘下单
- 数据源：WS 优先（wss://data-stream.binance.vision/ws/btcusdt@trade），失败回退 REST aggTrades 轮询
- TWAP：60s 滚动窗口，按每笔成交的持续时间加权
- 节奏：WS 实时推送（毫秒级），REST 兜底每 1s 轮询，TWAP 每 250ms 采样落盘
- 单实例：绑定 127.0.0.1:8767，绑定失败说明已有实例在跑，直接退出
- 暂停：data/btc_feed.off 存在时清空缓存、停止写数据（看板按钮控制）
- 落盘：data/btc_ticks_YYYYMMDD.jsonl，每行 {"ts","price","twap"}
"""
import asyncio
import bisect
import json
import logging
import socket
import time
from pathlib import Path

import websockets

import config
from feed import http_get

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OFF_FLAG = DATA / "btc_feed.off"
LOCK_PORT = 8767

SAMPLE_SECONDS = 0.25   # 曲线采样间隔（同 price-panel 的 sampleMs）
POLL_SECONDS = 1.0      # 行情轮询间隔
BACKFILL_PAGES = 24     # 初始回溯页数（每页 1000 笔）

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(DATA / "btc_feed.log", encoding="utf-8")],
)
log = logging.getLogger("bazhuai.btcfeed")


def out_path():
    return DATA / ("btc_ticks_%s.jsonl" % time.strftime("%Y%m%d"))


def paused():
    return OFF_FLAG.exists()


def fetch_json(url, timeout=8):
    return json.loads(http_get(
        url, timeout=timeout,
        headers={"User-Agent": "bazhuai-btcfeed/1.0"}).decode("utf-8"))


def page_url(from_id=None, end_time=None):
    url = config.BTC_API + "?symbol=BTCUSDT&limit=1000"
    if from_id is not None:
        url += "&fromId=%d" % from_id
    elif end_time is not None:
        url += "&endTime=%d" % end_time
    return url


class Collector:
    def __init__(self):
        self.trades = []    # [(成交秒, 价格, id)]，仅保留 TWAP 窗口内的；id 命名空间随数据源
        self.last_id = None      # REST aggTrade 序列（"a" 字段）
        self.ws_last_id = None   # WS trade 序列（"t" 字段），与 aggTrade 独立
        self.price = None
        self._last_ws_try = 0.0  # 上次尝试回 WS 的时间戳

    def _ingest(self, items, check_dup=True):
        added = 0
        for item in items or []:
            try:
                trade_id = int(item["a"])
                ts = float(item["T"]) / 1000.0
                price = float(item["p"])
            except (KeyError, TypeError, ValueError):
                continue
            if price <= 0:
                continue
            if check_dup and self.last_id is not None and trade_id <= self.last_id:
                continue
            bisect.insort_right(self.trades, (ts, price, trade_id))
            self.last_id = trade_id if self.last_id is None else max(self.last_id, trade_id)
            self.price = price
            added += 1
        if added:
            self._prune()
        return added

    def _ingest_ws(self, raw):
        """WS trade 消息：{"e":"trade","s":"BTCUSDT","t":id,"p":price,"q":qty,"T":ms,...}"""
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return 0
        if d.get("e") != "trade":
            return 0
        try:
            trade_id = int(d["t"])
            ts = float(d["T"]) / 1000.0
            price = float(d["p"])
        except (KeyError, TypeError, ValueError):
            return 0
        if price <= 0:
            return 0
        if self.ws_last_id is not None and trade_id <= self.ws_last_id:
            return 0
        bisect.insort_right(self.trades, (ts, price, trade_id))
        self.ws_last_id = trade_id if self.ws_last_id is None else max(self.ws_last_id, trade_id)
        self.price = price
        self._prune()
        return 1

    async def ws_run(self):
        """WS 主收流：持续收 trade 消息，直到异常/超时断开。正常不返回。"""
        kw = dict(proxy=None, ping_interval=20, close_timeout=3,
                  open_timeout=10, max_size=1 << 20)
        log.info("ws connect %s (direct)", config.BTC_WS)
        async with websockets.connect(config.BTC_WS, **kw) as ws:
            log.info("ws connected")
            while True:
                if paused():
                    return
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30)
                except asyncio.TimeoutError:
                    log.warning("ws recv timeout 30s, reconnect")
                    return
                self._ingest_ws(raw)

    def _prune(self):
        cutoff = time.time() - float(config.DRYX_BTC_TWAP_WINDOW) - 40
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.pop(0)

    def twap(self, now, trades=None):
        """60s 滚动 TWAP：每笔成交价持有到下一笔成交，按持续时间加权（同 price-panel）。"""
        data = self.trades if trades is None else trades
        if not data:
            return None
        window = float(config.DRYX_BTC_TWAP_WINDOW)
        lo = now - window
        times = [t for t, _, _ in data]
        idx = bisect.bisect_left(times, lo)
        if idx >= len(data):
            return None
        acc = 0.0
        for i in range(idx, len(data)):
            ts, price, _ = data[i]
            nxt = data[i + 1][0] if i + 1 < len(data) else now
            span = max(0.0, min(nxt, now) - max(ts, lo))
            acc += price * span
        covered = now - max(lo, data[idx][0])
        if covered <= 0:
            return None
        return acc / min(window, covered)

    def _write_history_samples(self):
        """用回溯到的成交补齐最近 320s 的 TWAP 采样，重启/暂停后曲线立刻完整。"""
        now = time.time()
        recs = []
        for sec in range(int(now) - 320, int(now) + 1):
            value = self.twap(float(sec), self.trades)
            if value is None:
                continue
            recs.append({"ts": sec, "price": round(float(value), 2),
                         "twap": round(float(value), 2)})
        if not recs:
            return
        try:
            with open(out_path(), "a", encoding="utf-8") as fh:
                for rec in recs:
                    fh.write(json.dumps(rec) + "\n")
        except OSError as exc:
            log.warning("backfill write failed: %s", exc)

    def backfill(self):
        """拉取最近 300s+TWAP 的成交明细，保证打开即有完整曲线。"""
        now = time.time()
        end = int(now * 1000)
        found = {}
        for _ in range(BACKFILL_PAGES):
            arr = fetch_json(page_url(end_time=end))
            if not isinstance(arr, list) or not arr:
                break
            for item in arr:
                try:
                    found[int(item["a"])] = item
                except (KeyError, TypeError, ValueError):
                    continue
            if now - float(arr[0]["T"]) / 1000.0 > 360:
                break
            end = int(arr[0]["T"]) - 1
        if not found:
            raise RuntimeError("no history")
        trades = []
        last_id = None
        for key in sorted(found):
            item = found[key]
            try:
                ts = float(item["T"]) / 1000.0
                price = float(item["p"])
            except (KeyError, TypeError, ValueError):
                continue
            if price <= 0:
                continue
            trades.append((ts, price, key))
            last_id = key if last_id is None else max(last_id, key)
        if not trades:
            raise RuntimeError("no history")
        self.trades = trades
        self.last_id = last_id
        self.price = trades[-1][1]
        self._write_history_samples()
        self._prune()

    def poll_once(self):
        for _ in range(6):
            arr = fetch_json(page_url(from_id=(self.last_id + 1)
                                     if self.last_id is not None else None))
            added = self._ingest(arr)
            if not isinstance(arr, list) or len(arr) < 1000 or not added:
                break

    async def poll_loop(self):
        backoff = 1.0
        use_ws = True
        while True:
            if paused():
                self.trades = []
                self.last_id = None
                self.ws_last_id = None
                self.price = None
                await asyncio.sleep(1.0)
                continue
            try:
                if self.last_id is None and not self.trades:
                    try:
                        await asyncio.to_thread(self.backfill)
                        log.info("btc backfill done, trades=%d", len(self.trades))
                    except Exception as be:
                        # backfill 失败不阻塞 WS：WS 连上后 trades 会自然填满
                        log.warning("backfill failed (ignore, ws will fill): %s", be)

                if use_ws:
                    try:
                        await self.ws_run()
                        # ws_run 正常返回（主动断 / 超时）→ 重置后重连
                        use_ws = True
                        backoff = 1.0
                        continue
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning("ws error: %s → fallback REST", exc)
                        use_ws = False
                        # WS 期间不更新 aggTrade ID；回退 REST 时必须从最新成交继续，不能追旧序号
                        self.last_id = None
                        self._last_ws_try = time.time()
                        backoff = 1.0

                # REST 兜底
                await asyncio.to_thread(self.poll_once)
                backoff = 1.0
                await asyncio.sleep(POLL_SECONDS)
                # 每 60s 尝试回 WS
                if time.time() - self._last_ws_try > 60:
                    use_ws = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("btc rest error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 8.0)

    async def sample_loop(self):
        while True:
            await asyncio.sleep(SAMPLE_SECONDS)
            if paused() or self.price is None:
                continue
            now = time.time()
            twap = self.twap(now)
            if twap is None:
                continue
            rec = {"ts": round(now, 3), "price": round(self.price, 2),
                   "twap": round(float(twap), 2)}
            try:
                with open(out_path(), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
            except OSError as exc:
                log.warning("write failed: %s", exc)


def acquire_lock():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(8)
        return sock
    except OSError:
        return None


async def accept_loop(sock):
    """接受并立即关闭探活连接，避免 backlog 塞满导致健康检查失败。"""
    sock.setblocking(False)
    loop = asyncio.get_running_loop()
    while True:
        try:
            conn, _ = await loop.sock_accept(sock)
            conn.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(0.5)


async def main(sock):
    collector = Collector()
    await asyncio.gather(collector.poll_loop(), collector.sample_loop(),
                         accept_loop(sock))


if __name__ == "__main__":
    lock = acquire_lock()
    if lock is None:
        log.info("another instance already running, exit")
        raise SystemExit(0)
    log.info("collector start, ws=%s rest=%s twap_window=%ss sample=%ss",
             config.BTC_WS, config.BTC_API, config.DRYX_BTC_TWAP_WINDOW, SAMPLE_SECONDS)
    try:
        asyncio.run(main(lock))
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()
