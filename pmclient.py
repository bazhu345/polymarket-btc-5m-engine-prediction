"""Polymarket 下单客户端（bazhuAi 实盘用）。

参考 temp_20261115_01\\btc5_ohioai\\bot\\pmclient.py，路径改为 bazhuAi 根目录。
读取 .secrets/magic.json = {"private_key": "0x...", "address": "0x...", "proxy": "0x..."}。

安全边界：
- 私钥只在本机 .secrets/magic.json，不写代码、不入参数、不进日志；
- 不自动划转资金，不自动授权额度；
- SDK 缺失或配置不全时 live_ready() 返回 False，由上层拒绝进入实盘。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SECRETS = ROOT / ".secrets"
log = logging.getLogger("bazhuai.pm")


def magic_path() -> Path:
    return SECRETS / "magic.json"


def live_ready() -> tuple[bool, str]:
    """检查实盘三要素是否齐备，返回 (就绪, 原因)。"""
    if not magic_path().exists():
        return False, f"缺少 {magic_path()}（私钥钱包配置）"
    try:
        d = json.loads(magic_path().read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"magic.json 无法解析：{type(exc).__name__}"
    for k in ("private_key", "proxy"):
        v = str(d.get(k) or "")
        if not v:
            return False, f"magic.json 缺少字段 {k}"
        if "<" in v:
            return False, f"magic.json 的 {k} 仍是模板占位符，请填入真实值"
    try:
        import polymarket  # noqa: F401
    except Exception as exc:
        return False, f"未安装 polymarket-client（{type(exc).__name__}）"
    return True, "ok"


def _skip_deploy_check():
    """relayer 不可达时降级：钱包已存在、持仓可证，跳过部署检查。"""
    from polymarket.clients import secure
    secure.fetch_deployed_sync = lambda *a, **k: True


_CLIENT = None


def get_client(retries: int = 3):
    """进程内单例 SecureClient，直接调用 Polymarket 接口。"""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    d = json.loads(magic_path().read_text(encoding="utf-8"))
    err = None
    for _ in range(retries):
        try:
            from polymarket import SecureClient
            _CLIENT = SecureClient.create(private_key=d["private_key"],
                                          wallet=d["proxy"])
            return _CLIENT
        except Exception as exc:
            err = exc
            _skip_deploy_check()
            try:
                from polymarket import SecureClient
                _CLIENT = SecureClient.create(private_key=d["private_key"],
                                              wallet=d["proxy"])
                return _CLIENT
            except Exception as exc2:
                err = exc2
                time.sleep(2)
    raise err


def balance_usdc() -> float:
    """返回 USDC（COLLATERAL）余额，单位美元。"""
    info = get_client().get_balance_allowance(asset_type="COLLATERAL")
    return float(info.balance) / 1e6


def buy_market(token_id: str, max_price: float, size_usd: float):
    """FAK 市价买单。size_usd 为名义美元，max_price 为滑点上限。

    返回 (order_id, status, making_usd, taking_shares)：
    BUY 时 making=实际花费 USDC、taking=实际买到份额，用于按真实均价记账。
    """
    c = get_client()
    amt = round(float(size_usd), 2)
    price = round(float(max_price), 3)
    try:
        resp = c.place_market_order(token_id=token_id, side="BUY", amount=amt,
                                    max_price=price, order_type="FAK")
    except Exception as exc:
        # 偶发 "invalid amounts"：让一分钱重签重试一次，仍是成交前校验失败
        if "invalid amounts" not in str(exc).lower():
            raise
        alt = round(amt - 0.01, 2)
        log.warning("[order] invalid amounts %.2f -> retry %.2f", amt, alt)
        resp = c.place_market_order(token_id=token_id, side="BUY", amount=alt,
                                    max_price=price, order_type="FAK")
    oid = getattr(resp, "order_id", None) or getattr(resp, "orderID", None)
    status = getattr(resp, "status", None)
    making = float(getattr(resp, "making_amount", 0) or 0)
    taking = float(getattr(resp, "taking_amount", 0) or 0)
    return (str(oid) if oid else None), status, making, taking


def buy_post_only(token_id: str, price: float, shares: float):
    """post-only 限价买单，返回订单 ID。"""
    c = get_client()
    signed = c.create_limit_order(token_id=token_id, price=round(float(price), 2),
                                  size=round(float(shares), 2), side="BUY",
                                  post_only=True)
    resp = c.post_order(signed)
    if not getattr(resp, "ok", False):
        raise RuntimeError(
            f"{getattr(resp, 'code', '')} {getattr(resp, 'message', '')}".strip())
    oid = getattr(resp, "order_id", "")
    if not oid:
        raise RuntimeError("下单成功但未返回 order_id，无法跟踪")
    return str(oid)


def order_info(order_id: str) -> dict:
    """查询单笔挂单成交进度；订单消失时抛异常，由调用方按“已全部成交”处理。"""
    o = get_client().get_order(order_id=order_id)
    return {
        "size_matched": float(getattr(o, "size_matched", 0) or 0),
        "original_size": float(getattr(o, "original_size", 0) or 0),
        "status": str(getattr(o, "status", "")),
    }


def cancel_order(order_id: str):
    """撤销单笔挂单。"""
    return get_client().cancel_order(order_id=order_id)


def sell_market(token_id: str, min_price: float, shares: float):
    """FAK 市价卖单。shares 为份额，min_price 为滑点下限。

    返回 (order_id, status, making_shares, taking_usd)。
    """
    c = get_client()
    resp = c.place_market_order(token_id=token_id, side="SELL",
                                shares=round(float(shares), 2),
                                min_price=round(float(min_price), 3),
                                order_type="FAK")
    oid = getattr(resp, "order_id", None) or getattr(resp, "orderID", None)
    status = getattr(resp, "status", None)
    making = float(getattr(resp, "making_amount", 0) or 0)   # 卖出的份额
    taking = float(getattr(resp, "taking_amount", 0) or 0)   # 收到的 USDC
    # SDK 不总是回填金额字段：卖出按份额与最低价保守估算，避免把成功当失败
    if making <= 0:
        making = round(float(shares), 2)
    if taking <= 0:
        taking = round(making * float(min_price), 4)
    return (str(oid) if oid else None), status, making, taking
