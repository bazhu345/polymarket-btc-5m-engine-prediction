"""DryX 实盘执行层：把引擎的下单动作映射到 Polymarket CLOB。

职责
- 买单：FAK 市价（按美元金额下单，带滑点上限），返回真实成交均价与份额
- 卖单：FAK 市价（按份额，带滑点下限）
- 挂单：post-only 限价，订单落盘到 data/live_orders.json，重启后可继续跟踪
- 记账口径：一律使用交易所返回的 making/taking 反算均价，不假设按计划价成交

安全
- 三重确认：BAZHU_LIVE_CONFIRM=1、POLYMARKET_ENABLE_LIVE=1、.secrets/magic.json 齐备
- 私钥只由 pmclient 读取，本模块不接触
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import config
import pmclient

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "data" / "live_orders.json"
log = logging.getLogger("bazhuai.live")

# 余额/额度不足的交易所报错特征：命中即视为「账户余额不足」，引擎切 TEST（纸面）模式
_INSUFFICIENT_HINTS = (
    "not enough balance", "insufficient balance", "balance is not enough",
    "balance too low", "not enough allowance", "insufficient allowance",
    "insufficient funds", "not enough collateral", "not_enough_balance",
)


def insufficient_error(exc) -> bool:
    """交易所异常是否属于余额/额度不足（供引擎判定切换 TEST 模式）。"""
    text = str(exc).lower()
    return any(hint in text for hint in _INSUFFICIENT_HINTS)


@dataclass
class Fill:
    """一笔真实成交（taker 即市价单，maker 即挂单被吃）。"""
    ok: bool
    side: str = ""
    price: float = 0.0
    shares: float = 0.0
    notional: float = 0.0
    fee: float = 0.0
    order_id: str = ""
    status: str = ""
    reason: str = ""
    error: str = ""
    fee_estimated: bool = True


@dataclass
class MakerOrder:
    """一笔在场内的 post-only 挂单。"""
    order_id: str
    token_id: str
    side: str
    price: float
    shares: float
    reason: str
    slug: str = ""
    window_end: int = 0
    filled: float = 0.0
    created_at: float = 0.0
    status: str = "live"


@dataclass
class LiveExec:
    """实盘执行器。仅在 run.py 的 live 分支构造。"""

    dry_run: bool = False
    orders: list = field(default_factory=list)
    insufficient: str = ""   # 最近一次「余额不足」报错原文；非空 → 引擎切 TEST 模式

    def __post_init__(self):
        ready, why = pmclient.live_ready()
        if not ready:
            raise RuntimeError(f"实盘环境未就绪：{why}")
        if self.dry_run:
            raise RuntimeError("LiveExec 不允许在 dry_run=True 下构造")
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        if not STATE_PATH.exists():
            self.orders = []
            return
        try:
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            self.orders = [MakerOrder(**x) for x in raw if x.get("status") == "live"]
        except Exception as exc:
            log.warning("live_orders 读取失败：%s，按空处理", exc)
            self.orders = []

    def _save(self):
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(o) for o in self.orders],
                                      ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(STATE_PATH)
        except Exception as exc:
            log.warning("live_orders 落盘失败：%s", exc)

    # ---------- 查询 ----------
    def balance(self) -> float:
        try:
            return pmclient.balance_usdc()
        except Exception as exc:
            log.error("余额查询失败：%s", exc)
            return -1.0

    def pending(self) -> list:
        return [o for o in self.orders if o.status == "live"]

    # ---------- 交易 ----------
    def buy_taker(self, token_id: str, side: str, ask: float, shares: float,
                  slip: float, reason: str) -> Fill:
        """按金额 FAK 买入；shares 仅用于估算金额与最小额。"""
        usd = max(config.MIN_ORDER_NOTIONAL, round(shares * ask, 2))
        max_price = min(0.99, round(ask + slip, 3))
        try:
            oid, status, making, taking = pmclient.buy_market(
                token_id, max_price, usd)
        except Exception as exc:
            if insufficient_error(exc):
                self.insufficient = f"{type(exc).__name__}: {exc}"
            log.error("[live] BUY %s 失败 %s: %s", side, type(exc).__name__, exc)
            return Fill(ok=False, side=side, reason=reason,
                        error=f"{type(exc).__name__}: {exc}")
        if taking <= 0 or making <= 0:
            log.warning("[live] BUY %s 未成交 status=%s usd=%.2f", side, status, usd)
            return Fill(ok=False, side=side, status=str(status or "no_fill"),
                        order_id=oid or "", reason=reason, error="未成交")
        price = making / taking
        fee = taking * config.TAKER_FEE_RATE * price * (1 - price)
        log.warning("[live] BUY %s 成交 %.4f x %.4f = $%.4f (order=%s)",
                    side, price, taking, making, oid)
        return Fill(ok=True, side=side, price=price, shares=taking,
                    notional=making, fee=fee, order_id=oid or "",
                    status=str(status or "filled"), reason=reason)

    def sell_taker(self, token_id: str, side: str, bid: float, shares: float,
                   slip: float, reason: str) -> Fill:
        """按份额 FAK 卖出，返回实际回款。"""
        min_price = max(0.01, round(bid - slip, 3))
        try:
            oid, status, making, taking = pmclient.sell_market(
                token_id, min_price, shares)
        except Exception as exc:
            log.error("[live] SELL %s 失败 %s: %s", side, type(exc).__name__, exc)
            return Fill(ok=False, side=side, shares=shares, reason=reason,
                        error=f"{type(exc).__name__}: {exc}")
        if making <= 0 or taking <= 0:
            log.warning("[live] SELL %s 未成交 status=%s x%.2f", side, status, shares)
            return Fill(ok=False, side=side, shares=shares,
                        status=str(status or "no_fill"), order_id=oid or "",
                        reason=reason, error="未成交")
        price = taking / making
        log.warning("[live] SELL %s 成交 %.4f x %.4f = $%.4f (order=%s)",
                    side, price, making, taking, oid)
        return Fill(ok=True, side=side, price=price, shares=making,
                    notional=taking, order_id=oid or "",
                    status=str(status or "filled"), reason=reason,
                    fee_estimated=False)

    def place_maker(self, token_id: str, side: str, price: float,
                    shares: float, reason: str, slug: str = "",
                    window_end: int = 0):
        """挂 post-only 买单，成功后登记以便轮询/撤单。"""
        # Polymarket 规则：maker 最少 5 份
        shares = max(float(shares), float(config.MIN_ORDER_SHARES))
        try:
            oid = pmclient.buy_post_only(token_id, price, shares)
        except Exception as exc:
            if insufficient_error(exc):
                self.insufficient = f"{type(exc).__name__}: {exc}"
            log.warning("[live] 挂单 %s @%.2f x%.2f 失败：%s",
                        side, price, shares, exc)
            return None
        order = MakerOrder(order_id=oid, token_id=token_id, side=side,
                           price=float(price), shares=float(shares),
                           reason=reason, slug=slug, window_end=int(window_end),
                           created_at=time.time())
        self.orders.append(order)
        self._save()
        log.info("[live] 挂单 %s @%.2f x%.2f order=%s", side, price, shares, oid)
        return order

    def poll_makers(self) -> list:
        """轮询在场挂单，返回本轮增量成交 Fill 列表。"""
        fills = []
        changed = False
        for o in list(self.orders):
            if o.status != "live":
                continue
            try:
                info = pmclient.order_info(o.order_id)
                matched = float(info.get("size_matched") or 0)
            except Exception:
                # 订单已从簿上消失：视为全部成交
                matched = o.shares
            delta = matched - o.filled
            if delta > 1e-9:
                o.filled = matched
                changed = True
                fee = delta * config.TAKER_FEE_RATE * o.price * (1 - o.price)
                fills.append(Fill(ok=True, side=o.side, price=o.price,
                                  shares=delta, notional=delta * o.price,
                                  fee=fee, order_id=o.order_id,
                                  status="maker_fill", reason=o.reason))
                log.warning("[live] 挂单成交 %s @%.2f +%.2f", o.side, o.price, delta)
            if o.filled >= o.shares - 1e-9:
                o.status = "filled"
                changed = True
        if changed:
            self._save()
        return fills

    def cancel(self, order: MakerOrder, reason: str = "") -> bool:
        """撤单；已被吃掉则静默失败。"""
        try:
            pmclient.cancel_order(order.order_id)
            ok = True
        except Exception as exc:
            log.warning("[live] 撤单 %s 失败：%s", order.order_id, exc)
            ok = False
        order.status = "cancelled" if ok else order.status
        self._save()
        return ok

    def cancel_all(self, reason: str = "") -> int:
        n = 0
        for o in self.pending():
            if self.cancel(o, reason):
                n += 1
        return n


class PaperExec:
    """DryX 纸面执行器：复用实盘接口，以当前盘口模拟 taker/maker 成交。

    maker 采用保守简化：post-only 挂单时不得穿过当前 ask；之后 best ask
    回落到挂单价且深度足够时整笔成交，不模拟排队位置与部分成交。
    """

    def __init__(self):
        self.orders = []
        self.books = {}
        self._seq = 0

    def update_books(self, books):
        self.books = books

    def _next_id(self, prefix):
        self._seq += 1
        return f"paper-{prefix}-{self._seq}"

    def pending(self):
        return [o for o in self.orders if o.status == "live"]

    def buy_taker(self, token_id: str, side: str, ask: float, shares: float,
                  slip: float, reason: str) -> Fill:
        book = self.books.get(token_id) or {}
        current_ask = book.get("ask")
        if current_ask is None:
            return Fill(ok=False, side=side, reason=reason, error="纸面盘口无 ask")
        price = float(current_ask)
        if price > float(ask) + float(slip) + 1e-9:
            return Fill(ok=False, side=side, reason=reason,
                        status="no_fill", error="纸面卖价超过滑点上限")
        depth = book.get("ask_sz")
        # 订单薄深度必须完全满足交易数量，否则下单失败（不允许部分成交）
        if depth is not None and float(depth) + 1e-9 < float(shares):
            return Fill(ok=False, side=side, reason=reason,
                        status="no_fill", error="纸面盘口深度不足（订单薄数量<需求）")
        filled = float(shares)
        if filled <= 0 or filled * price + 1e-9 < config.MIN_ORDER_NOTIONAL:
            return Fill(ok=False, side=side, reason=reason,
                        status="no_fill", error="纸面盘口深度不足")
        fee = filled * config.TAKER_FEE_RATE * price * (1 - price)
        oid = self._next_id("taker")
        return Fill(ok=True, side=side, price=price, shares=filled,
                    notional=filled * price, fee=fee, order_id=oid,
                    status="filled", reason=reason)

    def place_maker(self, token_id: str, side: str, price: float,
                    shares: float, reason: str, slug: str = "",
                    window_end: int = 0):
        book = self.books.get(token_id) or {}
        ask = book.get("ask")
        if ask is None or float(price) >= float(ask) - 1e-9:
            # post-only 买单不能挂在当前卖价之上或与其相等
            return None
        order = MakerOrder(order_id=self._next_id("maker"), token_id=token_id,
                           side=side, price=float(price),
                           shares=max(float(shares), float(config.MIN_ORDER_SHARES)),
                           reason=reason, slug=slug, window_end=int(window_end),
                           created_at=time.time())
        self.orders.append(order)
        log.info("[paper] 挂单 %s @%.2f x%.2f order=%s",
                 side, price, order.shares, order.order_id)
        return order

    def poll_makers(self) -> list:
        fills = []
        for order in self.orders:
            if order.status != "live":
                continue
            if order.window_end and time.time() > order.window_end:
                order.status = "expired"
                continue
            book = self.books.get(order.token_id) or {}
            ask = book.get("ask")
            if ask is None or float(ask) > order.price + 1e-9:
                continue
            depth = book.get("ask_sz")
            if depth is not None and float(depth) + 1e-9 < order.shares:
                continue
            order.filled = order.shares
            order.status = "filled"
            fee = order.shares * config.TAKER_FEE_RATE * order.price * (1 - order.price)
            fills.append(Fill(ok=True, side=order.side, price=order.price,
                              shares=order.shares, notional=order.shares * order.price,
                              fee=fee, order_id=order.order_id,
                              status="maker_fill", reason=order.reason))
            log.warning("[paper] 挂单成交 %s @%.2f x%.2f",
                        order.side, order.price, order.shares)
        return fills

    def cancel(self, order: MakerOrder, reason: str = "") -> bool:
        if order.status != "live":
            return False
        order.status = "cancelled"
        return True

    def cancel_all(self, reason: str = "") -> int:
        return sum(1 for order in self.pending() if self.cancel(order, reason))
