"""行情层：Gamma 发现当前 5 分钟市场 + CLOB WebSocket 订单簿 + REST 兜底。

设计要点：
- 行情靠 WebSocket 推送，本地只维护最新买卖一价，0.5 秒定时读取内存即可，
  不对 REST 做 0.5 秒轮询，避免打满 CLOB 限流。
- WS 断线或某个 token 超过 STALE_SECONDS 没有更新时，才对单个 token 做一次 REST 兜底。
"""
import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime
import urllib.request

import aiohttp
import websockets

import config

log = logging.getLogger("bazhuai.feed")


def http_get(url, timeout=8, headers=None):
    """统一 REST GET：直连调用，不走代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers or {})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()



def _parse_list(value):
    if isinstance(value, list):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return []


def _levels_map(levels):
    """把 [{'price','size'}] 转成 {price: size}，丢弃 size<=0 的档位。"""
    out = {}
    for level in levels or []:
        try:
            price = round(float(level["price"]), 6)
            size = float(level.get("size") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if size > 0:
            out[price] = size
    return out


def _pick(levels, reverse):
    """返回 (最优价, 该档数量)；没有档位时返回 (None, None)。"""
    if not levels:
        return None, None
    price = max(levels) if reverse else min(levels)
    return price, levels[price]


def _size_at(levels, price):
    """取指定价位上的挂单量；价格缺失或未命中返回 None。"""
    try:
        return (levels or {}).get(round(float(price), 6))
    except (TypeError, ValueError):
        return None


class MarketFeed:
    def __init__(self):
        self.session = None
        self.market = None
        self.books = {}  # token_id -> {"bid","ask","ts","bid_sz","ask_sz"}
        self.depth = {}  # token_id -> {"bid": {price: size}, "ask": {price: size}}
        self._ws = None
        self._ws_task = None
        self._subscribed = set()
        self._stop = False

    async def _ensure_session(self):
        """维护 aiohttp 会话：固定直连，不读取系统/环境代理。"""
        if self.session is None:
            self.session = aiohttp.ClientSession(
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=8))
            log.info("行情 REST：直连")

    async def start(self):
        await self._ensure_session()
        await self.refresh_market()
        self._ws_task = asyncio.create_task(self._ws_loop())

    async def close(self):
        self._stop = True
        if self._ws_task:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        if self.session:
            await self.session.close()

    async def _fetch_markets(self, params):
        async with self.session.get(config.GAMMA_URL, params=params) as resp:
            return await resp.json()

    async def refresh_market(self):
        """取当前时间窗及相邻窗口，选正在交易且最快结束的一场。"""
        await self._ensure_session()
        now_window = int(time.time() // 300) * 300
        slugs = [f"{config.MARKET_SLUG_PREFIX}-{now_window + off}"
                 for off in (-300, 0, 300, 600, 900)]
        params = [("slug", s) for s in slugs]
        params += [("active", "true"), ("closed", "false"), ("limit", "10")]
        try:
            data = await self._fetch_markets(params)
        except Exception as exc:
            log.warning("gamma discover failed: %s", exc)
            data = []
        if not data:
            # 兼容 Gamma 不再对重复 slug 做 OR 的情况：逐个窗口再查一次
            for slug in slugs:
                try:
                    data += await self._fetch_markets(
                        [("slug", slug), ("active", "true"),
                         ("closed", "false"), ("limit", "2")])
                except Exception:
                    continue

        now = time.time()
        candidates = []
        for item in data:
            if not item.get("acceptingOrders") or item.get("slug") not in slugs:
                continue
            tokens = _parse_list(item.get("clobTokenIds"))
            outcomes = _parse_list(item.get("outcomes"))
            if len(tokens) != 2 or len(outcomes) != 2:
                continue
            up_idx = 0 if outcomes[0] in ("Up", "Yes") else 1
            try:
                start_ts = float(item["slug"].rsplit("-", 1)[1])
            except (KeyError, ValueError, IndexError):
                start_ts = 0.0
            end = item.get("endDate") or ""
            try:
                end_ts = datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp()
            except ValueError:
                end_ts = 0.0
            if end_ts <= 0 and start_ts > 0:
                end_ts = start_ts + 300.0  # endDate 缺失时按 5 分钟窗口兜底
            candidates.append({
                "slug": item["slug"],
                "start_ts": start_ts,
                "end_ts": end_ts,
                "tokens": {"Up": tokens[up_idx], "Down": tokens[1 - up_idx]},
            })

        live = [m for m in candidates if m["end_ts"] > now]
        live.sort(key=lambda m: m["end_ts"])
        picked = live[0] if live else None
        if picked and (self.market is None or picked["slug"] != self.market["slug"]):
            log.info("market: %s (start %.0fs ago, end in %.0fs)",
                     picked["slug"], now - picked["start_ts"], picked["end_ts"] - now)
            self.market = picked
            keep = set(picked["tokens"].values())
            self.books = {k: v for k, v in self.books.items() if k in keep}
            self._subscribed.clear()
            # 换场后主动断一次 WS，重连时只订阅当前两个 token，
            # 避免订阅集和 books 随交易场次无限增长。
            if self._ws is not None:
                try:
                    await self._ws.close()
                except Exception:
                    pass
            else:
                await self._ensure_subscription()

    async def _ensure_subscription(self):
        if not self.market:
            return
        assets = set(self.market["tokens"].values())
        if assets <= self._subscribed:
            return
        await self._subscribe(assets)

    async def _subscribe(self, assets):
        ws = self._ws
        if ws is None:
            return
        msg = {"assets_ids": sorted(assets), "type": "market"}
        try:
            await ws.send(json.dumps(msg))
        except Exception as exc:
            log.debug("ws subscribe failed: %s", exc)
            return
        self._subscribed |= set(assets)
        log.info("ws subscribe %d assets", len(assets))

    async def _ws_loop(self):
        self._ws = None
        backoff = 0.5
        while not self._stop:
            try:
                async with websockets.connect(
                        config.CLOB_WS, proxy=None,
                        ping_interval=5, ping_timeout=5, open_timeout=10) as ws:
                    self._ws = ws
                    self._subscribed.clear()
                    backoff = 0.5
                    await self._ensure_subscription()
                    async for raw in ws:
                        self._handle(raw)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.warning("ws disconnected: %s", exc)
            self._ws = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)

    def _handle(self, raw):
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        items = payload if isinstance(payload, list) else [payload]
        now = time.time()
        for item in items:
            event = item.get("event_type")
            token = item.get("asset_id")
            if not token:
                continue
            if event == "book":
                self._set_book(token, item.get("bids"), item.get("asks"), now)
            elif event == "price_change":
                bid = item.get("best_bid")
                ask = item.get("best_ask")
                if bid is None or ask is None:
                    for change in item.get("changes") or []:
                        if change.get("best_bid") is not None:
                            bid = change["best_bid"]
                        if change.get("best_ask") is not None:
                            ask = change["best_ask"]
                self._apply_changes(token, item)
                levels = self.depth.get(token) or {}
                if bid is None:
                    bid, _ = _pick(levels.get("bid"), True)
                if ask is None:
                    ask, _ = _pick(levels.get("ask"), False)
                self._set(token, bid, ask, now,
                          _size_at(levels.get("bid"), bid) if bid is not None else None,
                          _size_at(levels.get("ask"), ask) if ask is not None else None)
            elif event == "last_trade_price" and token not in self.books:
                price = item.get("price")
                self._set(token, price, price, now, 0.0, 0.0)

    def _set(self, token, bid, ask, ts, bid_sz=None, ask_sz=None):
        try:
            bid = float(bid) if bid is not None else None
            ask = float(ask) if ask is not None else None
            bid_sz = float(bid_sz) if bid_sz is not None else None
            ask_sz = float(ask_sz) if ask_sz is not None else None
        except (TypeError, ValueError):
            return
        if bid is None and ask is None:
            return  # 没有实际价格时不刷新时间戳，避免把旧盘口伪装成新盘口
        current = self.books.setdefault(
            token, {"bid": None, "ask": None, "ts": 0.0,
                    "bid_sz": None, "ask_sz": None})
        if bid is not None:
            if bid != current["bid"]:
                current["bid_sz"] = None   # 价格变了，旧档数量不再对应当前最优档
            if bid_sz is not None:
                current["bid_sz"] = bid_sz
            current["bid"] = bid
        if ask is not None:
            if ask != current["ask"]:
                current["ask_sz"] = None
            if ask_sz is not None:
                current["ask_sz"] = ask_sz
            current["ask"] = ask
        current["ts"] = ts

    def _set_book(self, token, bids, asks, ts):
        """用完整盘口快照重建档位表，并刷新最优价与数量。"""
        levels = {"bid": _levels_map(bids), "ask": _levels_map(asks)}
        self.depth[token] = levels
        bid, bid_sz = _pick(levels["bid"], True)
        ask, ask_sz = _pick(levels["ask"], False)
        self._set(token, bid, ask, ts, bid_sz, ask_sz)

    def _apply_changes(self, token, item):
        """把 price_change 的增量档位并入本地档位表（用于取最优档数量）。"""
        changes = item.get("changes")
        if not changes:
            changes = [item] if item.get("price") is not None else []
        levels = self.depth.setdefault(token, {"bid": {}, "ask": {}})
        for change in changes:
            side = str(change.get("side") or "").upper()
            book = (levels["bid"] if side in ("BUY", "BID")
                    else levels["ask"] if side in ("SELL", "ASK") else None)
            if book is None:
                continue
            try:
                price = round(float(change["price"]), 6)
                size = float(change.get("size") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if size <= 0:
                book.pop(price, None)
            else:
                book[price] = size

    async def _fetch_book(self, token):
        try:
            async with self.session.get(
                    f"{config.CLOB_REST}/book",
                    params={"token_id": token},
                    timeout=aiohttp.ClientTimeout(total=4)) as resp:
                data = await resp.json()
            return token, data.get("bids"), data.get("asks")
        except Exception as exc:
            log.debug("rest book failed: %s", exc)
            return token, None, None

    def stale_tokens(self):
        """当前市场里盘口超过 STALE_SECONDS 未更新的 token 列表。"""
        if not self.market:
            return []
        now = time.time()
        return [token for token in self.market["tokens"].values()
                if not (self.books.get(token)
                        and now - self.books[token]["ts"] < config.STALE_SECONDS)]

    async def refresh_stale(self):
        """只对真正过期的 token 做 REST 兜底，两个 token 并发拉取。"""
        if not self.market:
            return
        stale = self.stale_tokens()
        if not stale:
            return
        await self._ensure_session()
        results = await asyncio.gather(*(self._fetch_book(t) for t in stale))
        ts = time.time()
        for token, bids, asks in results:
            if bids is None and asks is None:
                continue
            self._set_book(token, bids, asks, ts)

    def mid(self, token):
        book = self.books.get(token) or {}
        bid, ask = book.get("bid"), book.get("ask")
        if bid is None and ask is None:
            return None
        if bid is None:
            return ask
        if ask is None:
            return bid
        return (bid + ask) / 2

    def elapsed(self):
        if not self.market:
            return None
        return time.time() - self.market["start_ts"]

    def seconds_left(self):
        if not self.market:
            return None
        return self.market["end_ts"] - time.time()
