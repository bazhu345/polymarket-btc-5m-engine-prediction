"""DryX 本地看板：只读实盘/纸面数据，提供交易与风控视图。

纯标准库，与交易进程完全独立；只读行情与交易数据，手工指令通过文件队列传递。
启动：  & ..\\polymarket_straddle_mm\\.venv\\Scripts\\python.exe dashboard.py
        -> http://127.0.0.1:8766
"""
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import config
from feed import http_get
import runtime_params

# 输出统一 UTF-8（重定向到文件时 Windows 默认 GBK 会炸）
import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "run_live_engine.log"
PID_FILE = ROOT / "data" / "engine.pid"
MANUAL_CMD = ROOT / "data" / "manual_cmd.json"
MANUAL_ACK = ROOT / "data" / "manual_ack.json"
REVERSE_BLOCK_FILE = ROOT / "data" / "reverse_block.json"
LIVE_ORDERS_FILE = ROOT / "data" / "live_orders.json"   # 实盘执行器落盘的在场 maker 挂单
INVALID_MARKET_FILE = ROOT / "data" / "invalid_markets.json"   # 平台维护/行情冻结场次黑名单


def _invalid_slugs():
    """平台维护等无效场次：不计入盈亏、连输连赢与最近涨跌。"""
    try:
        data = json.loads(INVALID_MARKET_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    slugs = data.get("slugs") if isinstance(data, dict) else data
    return {str(s) for s in (slugs or [])}


# ---------------- Polymarket 平台状态 / outcome 核验 ----------------
PM_STATUS_URL = "https://status.polymarket.com/summary.json"
PM_STATUS_TTL = 30.0
_PM_STATUS_CACHE = {"at": 0.0, "data": None}
_OUTCOME_CACHE = {}          # slug -> {"winner": "Up"/"Down"/None, "at": ts}


def _pm_status():
    """查询 status.polymarket.com：是否维护中（缓存 30s，失败按正常处理）。"""
    now = time.time()
    if _PM_STATUS_CACHE["data"] and now - _PM_STATUS_CACHE["at"] < PM_STATUS_TTL:
        return _PM_STATUS_CACHE["data"]
    data = {"maintenance": False, "status": "unknown", "name": None,
            "start": None, "checked_at": round(now, 1), "error": None}
    try:
        raw = http_get(PM_STATUS_URL, timeout=5,
                       headers={"User-Agent": "bazhuAi-dashboard/1.0"})
        payload = json.loads(raw.decode("utf-8", "replace"))
        page = payload.get("page") or {}
        data["status"] = str(page.get("status") or "unknown").upper()
        data["maintenance"] = data["status"] in ("UNDERMAINTENANCE", "SOMEUNDERMAINTENANCE")
        for item in payload.get("activeMaintenances") or []:
            if str(item.get("status") or "").upper() == "INPROGRESS":
                data["maintenance"] = True
                data["name"] = item.get("name")
                data["start"] = item.get("start")
                break
    except Exception as exc:      # 网络异常：不误报维护
        data["error"] = str(exc)
    _PM_STATUS_CACHE.update(at=now, data=data)
    return data


def _market_outcome(slug):
    """用 Gamma 已收盘数据核验 outcome：返回 'Up' / 'Down' / None（未收盘或查询失败）。"""
    now = time.time()
    hit = _OUTCOME_CACHE.get(slug)
    if hit and now - hit["at"] < 300:
        return hit["winner"]
    winner = None
    try:
        url = f"https://gamma-api.polymarket.com/markets?slug={slug}&closed=true"
        raw = http_get(url, timeout=6)
        rows = json.loads(raw.decode("utf-8", "replace")) or []
        if rows:
            row = rows[0] if isinstance(rows, list) else rows
            outcomes = row.get("outcomes") or []
            prices = row.get("outcomePrices") or []
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
            if isinstance(prices, str):
                prices = json.loads(prices)
            best, best_px = None, -1.0
            for name, px in zip(outcomes, prices):
                try:
                    val = float(px)
                except (TypeError, ValueError):
                    continue
                if val > best_px:
                    best, best_px = name, val
            if best is not None and best_px >= 0.5:
                winner = str(best)
    except Exception:
        return None
    _OUTCOME_CACHE[slug] = {"winner": winner, "at": now}
    return winner


OUTCOME_TTL = 600.0   # 核验结果展示 10 分钟


def _outcomes(limit=10):
    """最近 limit 场已核验出结果的 outcome（未出结果或已超过 10 分钟的不返回）。"""
    local = {}
    for rec in _streak_events():
        if rec.get("event") == "settle" and rec.get("slug"):
            local[rec["slug"]] = rec.get("winner")
    slug_ts = {}
    for rec in _recent_market_results(limit * 4):
        slug_ts[rec["slug"]] = rec["ts"]
    if not slug_ts:      # 兜底：用最近结算场次
        for rec in _streak_events():
            slug = rec.get("slug")
            if rec.get("event") == "settle" and slug:
                try:
                    slug_ts[slug] = int(str(slug).rsplit("-", 1)[-1]) + MARKET_SECONDS
                except (ValueError, IndexError):
                    continue
    now = time.time()
    rows = []
    for slug, ts in sorted(slug_ts.items(), key=lambda kv: kv[1], reverse=True):
        if ts > now or now - ts > OUTCOME_TTL:   # 未收盘 / 已超过展示期
            continue
        winner = _market_outcome(slug)
        if not winner:                            # 只展示已核验出结果的场次
            continue
        rows.append({"slug": slug, "ts": ts, "time": _clock(ts), "winner": winner,
                     "local": local.get(slug), "invalid": slug in _invalid_slugs()})
        if len(rows) >= limit:
            break
    return rows

# DryX 策略参数（看板“策略参数”弹窗在 DryX 模式下展示这些）
DRYX_PARAM_KEYS = [
    "DRYX_MIN_SECONDS", "DRYX_ASK_MIN", "DRYX_SHARES", "DRYX_RETRY_SECONDS",
    "DRYX_MAKER_PRICE", "DRYX_MAKER_SHARES",
    "DRYX_LEAD_HEDGE_ENABLED", "DRYX_LEAD_HEDGE_MAX_PRICE",
    "DRYX_LEAD_HEDGE_PRICE", "DRYX_LEAD_HEDGE_SHARES",
    "DRYX_ZERO_CROSS_ENABLED", "DRYX_ZERO_CROSS_SECONDS",
    "DRYX_ZERO_CROSS_HIGH_ASK", "DRYX_ZERO_CROSS_PRICE", "DRYX_ZERO_CROSS_SHARES",
    "DRYX_ZERO_CROSS_HOLD_SECONDS",
    "DRYX_LATE_TAKE_ENABLED", "DRYX_LATE_TAKE_SECONDS",
    "DRYX_LATE_TAKE_MAX_ASK", "DRYX_LATE_TAKE_USD",
    "DRYX_MART_START_SHIFT",
    "DRYX_MART_GLOBAL_ENABLED",
    "DRYX_BURST_MART_ENABLED",
    "DRYX_LATE_TAKE_IGNORE_CUTOFF",
    "DRYX_MANY_CROSS_ENABLED", "DRYX_MANY_CROSS_CROSSES",
    "DRYX_MANY_CROSS_SECONDS", "DRYX_MANY_CROSS_USD",
    "DRYX_MANY_CROSS_IGNORE_CUTOFF",
    "DRYX_CROSS9_ENABLED", "DRYX_CROSS9_CROSSES", "DRYX_CROSS9_SHARES",
    "DRYX_CROSS9_HEDGE_PRICE", "DRYX_CROSS9_HEDGE_SHARES",
    "DRYX_CROSS15_ENABLED", "DRYX_CROSS15_CROSSES", "DRYX_CROSS15_USD",
    "DRYX_CROSS15_DEADLINE_SECONDS", "DRYX_CROSS15_ASK_MIN",
    "DRYX_CROSS15_ASK_MID_MAX", "DRYX_CROSS15_ASK_HIGH_MIN",
    "DRYX_CROSS15_ASK_HIGH_MAX",
    "DRYX_JUMP_ENABLED", "DRYX_JUMP_START", "DRYX_JUMP_END",
    "DRYX_JUMP_DELTA", "DRYX_JUMP_MAX_ASK", "DRYX_JUMP_MIN_CROSSES",
    "DRYX_JUMP_SHARES",
    "DRYX_EDGEJUMP_ENABLED", "DRYX_EDGEJUMP_START", "DRYX_EDGEJUMP_END",
    "DRYX_EDGEJUMP_DELTA", "DRYX_EDGEJUMP_DELTA_MAX", "DRYX_EDGEJUMP_MAX_ASK", "DRYX_EDGEJUMP_SHARES",
    "DRYX_SPIKERET_START_SECONDS", "DRYX_SPIKERET_RISE_WINDOW",
    "DRYX_SPIKERET_RISE_MIN", "DRYX_SPIKERET_PEAK_MIN",
    "DRYX_SPIKERET_RETRACE_SECONDS", "DRYX_SPIKERET_RETRACE_MIN",
    "DRYX_SPIKERET_ASK_LO", "DRYX_SPIKERET_ASK_HI", "DRYX_SPIKERET_SHARES",
    "DRYX_RECOVER55_ENABLED", "DRYX_RECOVER55_START", "DRYX_RECOVER55_END",
    "DRYX_RECOVER55_LOW", "DRYX_RECOVER55_HIGH", "DRYX_RECOVER55_WINDOW",
    "DRYX_RECOVER55_SHARES",
    "DRYX_FIRSTCROSS_ENABLED", "DRYX_FIRSTCROSS_LO", "DRYX_FIRSTCROSS_HI",
    "DRYX_FIRSTCROSS_MID_MIN", "DRYX_FIRSTCROSS_END", "DRYX_FIRSTCROSS_SHARES",
    "DRYX_NIGHT2159_ENABLED", "DRYX_NIGHT2159_START", "DRYX_NIGHT2159_EDGE_MIN",
    "DRYX_NIGHT2159_SHARES", "DRYX_NIGHT2159_STOP_ENABLED", "DRYX_NIGHT2159_STOP_LOSS_USD",
    "DRYX_LATE290_ENABLED", "DRYX_LATE290_SECONDS", "DRYX_LATE290_END",
    "DRYX_LATE290_MIN_ASK", "DRYX_LATE290_MAX_ASK", "DRYX_LATE290_SHARES",
    "DRYX_LATE290_IGNORE_CUTOFF", "DRYX_LATE290_IGNORE_SAME_SIDE",
    "DRYX_LATE290_IGNORE_DEDUP",
    "DRYX_QUIET4_ENABLED", "DRYX_QUIET4_QUIET_SECONDS", "DRYX_QUIET4_WINDOW_END",
    "DRYX_QUIET4_CROSSES", "DRYX_QUIET4_MAX_ASK", "DRYX_QUIET4_SHARES",
    "DRYX_QUIET4_IGNORE_SAME_SIDE", "DRYX_QUIET4_IGNORE_DEDUP",
    "DRYX_LATE98_IGNORE_SAME_SIDE", "DRYX_CROSS100B_IGNORE_SAME_SIDE",
    "DRYX_CROSS20_ENABLED", "DRYX_CROSS20_CROSSES", "DRYX_CROSS20_SHARES",
    "DRYX_ZC_HEDGE_ENABLED", "DRYX_ZC_HEDGE_MID_PRICE", "DRYX_ZC_HEDGE_MAX_PRICE",
    "DRYX_ZC_HEDGE_GAP_LO", "DRYX_ZC_HEDGE_GAP_HI", "DRYX_ZC_HEDGE_SHARES",
    "DRYX_BREAK05_ENABLED", "DRYX_BREAK05_THRESHOLD", "DRYX_BREAK05_SHARES",
    "DRYX_MA_BREAK_ENABLED", "DRYX_MA_BREAK_SECONDS", "DRYX_MA_BREAK_USD",
    "DRYX_MA_BREAK_MAX_TRADES", "DRYX_MA_BREAK_MAX_SHARES",
    "DRYX_MA_BREAK_PRICE_GUARD", "DRYX_MA_BREAK_EDGE_MIN",
    "DRYX_MA_BREAK_HEDGE_ENABLED", "DRYX_MA_BREAK_HEDGE_MIN_SHARES",
    "DRYX_MA_BREAK_HEDGE_PRICE", "DRYX_MA_BREAK_HEDGE_SHARES",
    "DRYX_DIPBUY_ENABLED", "DRYX_DIPBUY_EDGE_MIN",
    "DRYX_DIPBUY_PRICE", "DRYX_DIPBUY_SHARES", "DRYX_DIPBUY_CROSS_WINDOW",
    "DRYX_DIPBUY_CANCEL_SECONDS",
    "DRYX_LEAD_FLAT_TICKS",
    "DRYX_EBRK_ENABLED", "DRYX_EBRK_EDGE_MIN",
    "DRYX_EBRK_CROSSES", "DRYX_EBRK_HOLD_TICKS", "DRYX_EBRK_USD",
    "DRYX_OBRK_ENABLED", "DRYX_OBRK_CROSSES", "DRYX_OBRK_HOLD_TICKS",
    "DRYX_OBRK_USD",
    "DRYX_GAPCROSS_MAX_ELAPSED",
    "DRYX_GAPCROSS_ENABLED", "DRYX_GAPCROSS_SECONDS", "DRYX_GAPCROSS_SHARES",
    "DRYX_GAPCROSS_HEDGE_PRICE", "DRYX_GAPCROSS_HEDGE_SHARES",
    "DRYX_CROSS100B_ENABLED", "DRYX_CROSS100B_GAP_SECONDS",
    "DRYX_CROSS100B_T1_MAX_SECONDS", "DRYX_CROSS100B_OLD_LEAD_MAX_ASK",
    "DRYX_CROSS100B_OLD_LEAD_BREACH_SECONDS",
    "DRYX_CROSS100B_ENTRY_MAX_ASK", "DRYX_CROSS100B_SHARES",
    "DRYX_CROSS100B_RETRY_MAX", "DRYX_CROSS100B_RETRY_SECONDS",
    "DRYX_CROSS100B_RETRY_BUMP", "DRYX_CROSS100B_RETRY_MAX_ASK",
    "DRYX_START_EDGE_ENABLED", "DRYX_START_EDGE_SECONDS",
    "DRYX_START_EDGE_MIN", "DRYX_START_EDGE_SHARES",
    "DRYX_OPEN60_ENABLED", "DRYX_OPEN60_SNAPSHOT_SECONDS",
    "DRYX_OPEN_DN_ENABLED", "DRYX_OPEN_DN_SECONDS",
    "DRYX_OPEN_DN_MIN_ASK", "DRYX_OPEN_DN_SHARES",
    "DRYX_OPENDN69_WINDOW_SECONDS", "DRYX_OPENDN69_MIN_EDGE",
    "DRYX_OPENDN69_MIN_ASK", "DRYX_OPENDN69_PRICE", "DRYX_OPENDN69_SHARES",
    "DRYX_OPENDN69_HEDGE_PRICE", "DRYX_OPENDN69_HEDGE_SHARES",
    "DRYX_OPENDN69_CANCEL_SECONDS", "DRYX_OPENDN69_PAUSE_STREAK",
    "DRYX_EARLY_EDGE_ENABLED", "DRYX_EARLY_EDGE_SECONDS",
    "DRYX_EARLY_EDGE_EDGE", "DRYX_EARLY_EDGE_SHARES",
    "DRYX_OPEN60_MIN_EDGE", "DRYX_OPEN60_SECONDS",
    "DRYX_OPEN60_ENTRY_DEADLINE", "DRYX_OPEN60_MIN_MID",
    "DRYX_OPEN60_MAX_ASK", "DRYX_OPEN60_USD",
    "DRYX_LOWEDGE_ENABLED", "DRYX_LOWEDGE_INIT_MAX",
    "DRYX_LOWEDGE_SECONDS", "DRYX_LOWEDGE_EDGE", "DRYX_LOWEDGE_USD",
    "DRYX_TARGET_USD", "DRYX_DAILY_LOSS_LIMIT",
    "DRYX_SPREAD_MAX", "DRYX_DEPTH_MIN",
    "DRYX_SAME_SIDE_NO_ADD",
]
PYTHON = sys.executable


def active_log():
    """取最新的 DryX 实盘或纸面引擎日志。"""
    candidates = list(ROOT.glob("run_dryx*.log")) + list(ROOT.glob("run_live*.log"))
    if not candidates:
        return LOG_PATH
    return max(candidates, key=lambda path: path.stat().st_mtime)


def _jsonl_stem():
    """当前 DryX mode 对应的数据包前缀（live / dryx paper）。"""
    st = _read_engine_status()
    return "bazhuai_live" if st["mode"] == "live" else "bazhuai_dryx"


def _bj_bucket(ts):
    """北京时间分档名，如 20261129_16（与 engine._bj_bucket 同口径）。"""
    t = time.gmtime(float(ts) + 8 * 3600)
    hours = max(1, int(getattr(config, "JSONL_ROTATE_HOURS", 8)))
    hour = (t.tm_hour // hours) * hours
    return "%04d%02d%02d_%02d" % (t.tm_year, t.tm_mon, t.tm_mday, hour)


def jsonl_paths():
    """全部数据包：旧版单文件 + 按北京时间分档的段文件（按名称升序 = 时间顺序）。"""
    stem = _jsonl_stem()
    data_dir = ROOT / "data"
    legacy = data_dir / (stem + ".jsonl")
    segs = sorted(data_dir.glob(stem + "_*.jsonl"))
    return ([legacy] if legacy.exists() else []) + segs


def jsonl_for_slug(slug):
    """按 slug 的开盘时间直接定位所属数据包；不存在返回 None。
    兼容纯数字 slug（如 1796384700）：直接当作开盘时间戳定位分档。"""
    s = str(slug)
    if s.isdigit():
        ts = float(s)
    else:
        try:
            ts = float(s.rsplit("-", 1)[1])
        except (ValueError, IndexError):
            return None
    path = ROOT / "data" / ("%s_%s.jsonl" % (_jsonl_stem(), _bj_bucket(ts)))
    return path if path.exists() else None


def _slug_files(slug):
    """优先只读该市场所属数据包；旧数据没有分档时回退到全部数据包（仅删除用）。"""
    exact = jsonl_for_slug(slug)
    return [exact] if exact else jsonl_paths()


def _slug_read_files(slug):
    """读取用：命中分档就只读该包。纯数字 slug 若未命中分档说明数据不存在，
    不再回退读 11MB 旧版单文件（避免误读+拖慢浮窗）；仅带前缀的旧 slug 才回退。"""
    exact = jsonl_for_slug(slug)
    if exact:
        return [exact]
    if slug and not str(slug).isdigit():
        legacy = ROOT / "data" / (_jsonl_stem() + ".jsonl")
        return [legacy] if legacy.exists() else []
    return []


def active_jsonl():
    """当前正在写入的数据包（按修改时间取最新，兼容尚未分档的旧文件）。"""
    paths = jsonl_paths()
    if paths:
        try:
            return max(paths, key=lambda path: path.stat().st_mtime)
        except OSError:
            return paths[-1]
    return ROOT / "data" / (_jsonl_stem() + ".jsonl")


# 规则 → 启用开关；未列出的规则视为常开（没有独立的 ENABLED 开关）
RULE_ENABLE_KEYS = {
    "dryx_burst": "DRYX_BURST_ENABLED",
    "dryx_edgecross": "DRYX_EDGECROSS_ENABLED",
    "dryx_cross20": "DRYX_CROSS20_ENABLED",
    "dryx_cross15": "DRYX_CROSS15_ENABLED",
    "dryx_cross10m": "DRYX_CROSS10M_ENABLED",
    "dryx_cross9": "DRYX_CROSS9_ENABLED",
    "dryx_stable": "DRYX_STABLE_ENABLED",
    "dryx_open60": "DRYX_OPEN60_ENABLED",
    "dryx_open_dn20": "DRYX_OPEN_DN_ENABLED",
    "dryx_open_dn69": "DRYX_OPENDN69_ENABLED",
    "dryx_early_edge": "DRYX_EARLY_EDGE_ENABLED",
    "dryx_open45": "DRYX_OPEN45_ENABLED",
    "dryx_late15": "DRYX_LATE15_ENABLED",
    "dryx_late98": "DRYX_LATE98_ENABLED",
    "dryx_late_take": "DRYX_LATE_TAKE_ENABLED",
    "dryx_many_cross": "DRYX_MANY_CROSS_ENABLED",
    "dryx_zero_cross": "DRYX_ZERO_CROSS_ENABLED",
    "dryx_zc_late": "DRYX_ZC_LATE_ENABLED",
    "dryx_zc_hedge": "DRYX_ZC_HEDGE_ENABLED",
    "dryx_break05": "DRYX_BREAK05_ENABLED",
    "dryx_ma_break": "DRYX_MA_BREAK_ENABLED",
    "dryx_gapcross": "DRYX_GAPCROSS_ENABLED",
    "dryx_cross100b": "DRYX_CROSS100B_ENABLED",
    "dryx_ebrk": "DRYX_EBRK_ENABLED",
    "dryx_obrk": "DRYX_OBRK_ENABLED",
    "dryx_dipbuy": "DRYX_DIPBUY_ENABLED",
    "dryx_dual25": "DRYX_DUAL25_ENABLED",
    "dryx_jump": "DRYX_JUMP_ENABLED",
    "dryx_edgejump": "DRYX_EDGEJUMP_ENABLED",
    "dryx_spikeret": "DRYX_SPIKERET_ENABLED",
    "dryx_recover55": "DRYX_RECOVER55_ENABLED",
    "dryx_firstcross": "DRYX_FIRSTCROSS_ENABLED",
    "dryx_night2159": "DRYX_NIGHT2159_ENABLED",
    "dryx_late290": "DRYX_LATE290_ENABLED",
    "dryx_quiet4rev": "DRYX_QUIET4_ENABLED",
    "dryx_lead_ma_rev": "DRYX_LEAD_MA_REV_ENABLED",
    "dryx_forecast150s": "DRYX_FORECAST150S_ENABLED",
    "dryx_start_edge": "DRYX_START_EDGE_ENABLED",
    "dryx_lowedge": "DRYX_LOWEDGE_ENABLED",
    "dryx_leaddrop": "DRYX_LEADDROP_ENABLED",
    "dryx_retrace": "DRYX_RETRACE_ENABLED",
    "dryx_g_short": "DRYX_GSHORT_ENABLED",
}

# 各规则的北京暂停时段（开盘时刻命中则整场不执行），用于看板"禁行时间"展示
RULE_PAUSE_WINDOWS = {
    "dryx_early_edge": ["0-1", "3-4", "8-12", "17-18", "22-23"],
    "dryx_edgejump": ["9-10", "12-13", "19-20", "23-24"],
    "dryx_quiet4rev": ["1-3", "13-14", "19-20"],
    "dryx_open_dn20": ["6-13", "18-21"],
    "dryx_open60": ["8-12"],
    "dryx_edgecross": ["7-8", "18-19", "20-21"],
    "dryx_cross100b": ["8-9", "15-16"],
    "dryx_late98": ["0-1"],
    "dryx_night2159": ["0-21", "22-24"],
}
# 全局时段跳过（与 config.DRYX_GLOBAL_SKIP_HOURS 一致：0,1,4,7,8,15,17,18,20）：这些北京开盘小时整场不交易
GLOBAL_SKIP_HOURS = ["0-2", "4-5", "7-9", "15-16", "17-19", "20-21"]

# 回测结论标签（rule_backtest.py 实盘 19 天 + test 3 天）：
# 加仓 / 保持 / 保护（保留但加限制）/ 观察（样本不足）/ 停用（边际为负）
RULE_PLAN = {
    "dryx_cross20":   ("加仓", "30笔 70%胜率 ROI+25.5%，去前3笔仍+32.9 → 份数 5→7"),
    "dryx_break05":   ("保持", "93笔 +20.18，去前3笔仍+32.3；22时最好、12时最差"),
    "dryx_gapcross":  ("保持", "130笔 +16.68，去前3笔仍+30.0；03时最好、11时最差"),
    "dryx_lead_ma_rev": ("保持", "28笔 +7.16，ROI+7.5%"),
    "dryx_stable":    ("保护", "最高盈利但单笔最差-14.83、最长连亏6 → 单场上限≤$6，跳过01时"),
    "dryx_edgecross": ("保护", "靠19时支撑，07时-19.92 → 建议跳过07时"),
    "dryx_cross100b": ("保护", "整体+7.69，00时-13.13 → 建议跳过00时"),
    "dryx_start_edge": ("观察", "实盘35笔100%胜率异常，疑似选择性触发 → 建议1份小仓复验"),
    "dryx_break90":   ("观察", "仅5笔样本，暂不下结论"),
    "dryx_many_cross": ("停用", "13笔 -3.64，ROI-13.5%，校准edge -0.11"),
    "dryx_late290":   ("停用", "实盘 -1.65、test -0.24，校准edge -0.16"),
    "dryx_onecross":  ("停用", "72笔仅 +0.79，靠少数大单，最差单笔 -10.66"),
    "manual_taker":   ("停用", "318笔胜率83%却仅+1.72，手续费吞噬全部收益"),
}


# 当前引擎已不存在的历史规则：只在旧数据里出现，不再显示在连庄列表
_ENGINE_RULE_CACHE = {"mtime": None, "rules": None}


def _pause_active_now(windows):
    """当前北京时间是否落在某个暂停时段内（窗口如 "8-12"、"19:25-21"）。"""
    if not windows:
        return False
    t = time.gmtime(time.time() + 8 * 3600)
    cur = t.tm_hour * 60 + t.tm_min
    for win in windows:
        try:
            a, b = win.split("-")

            def _to_min(s):
                if ":" in s:
                    h, m = s.split(":")
                    return int(h) * 60 + int(m)
                return int(s) * 60

            if _to_min(a) <= cur < _to_min(b):
                return True
        except (ValueError, AttributeError):
            continue
    return False


def _engine_rule_names():
    """扫描当前 engine.py 里的 dryx_* 规则名；读不到时返回 None（不做过滤）。"""
    try:
        mtime = ENGINE_SOURCE.stat().st_mtime
    except OSError:
        return None
    if _ENGINE_RULE_CACHE["mtime"] == mtime:
        return _ENGINE_RULE_CACHE["rules"]
    try:
        source = ENGINE_SOURCE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rules = set(re.findall(r'"(dryx_[a-z0-9_]+)"', source))
    _ENGINE_RULE_CACHE.update(mtime=mtime, rules=rules)
    return rules


def _enabled_rule_map():
    """当前各规则是否激活：热参数优先，缺省回落到 config 默认值。"""
    try:
        values, _ = runtime_params.read()
    except Exception:
        values = {}
    out = {}
    only = int(getattr(config, "DRYX_FORECAST_ONLY", 0) or 0)
    extra_rules = {"dryx_%s" % str(x).strip().lower()
                   for x in (getattr(config, "DRYX_FORECAST_EXTRA_RULES", []) or [])}
    for rule, key in RULE_ENABLE_KEYS.items():
        value = values.get(key)
        if value is None:
            value = getattr(config, key, 1)
        enabled = int(value or 0) != 0
        if only and rule != "dryx_forecast150s" and rule not in extra_rules:
            enabled = False
        out[rule] = enabled
    return out


def _mart_start_shift():
    """倍投起倍连输场数的统一后移量（热参数优先，缺省回落 config）。"""
    try:
        values, _ = runtime_params.read()
    except Exception:
        values = {}
    value = values.get("DRYX_MART_START_SHIFT")
    if value is None:
        value = getattr(config, "DRYX_MART_START_SHIFT", 0)
    try:
        return max(0, int(_num(value)))
    except (TypeError, ValueError):
        return 0


def _flag_enabled(key, default=True):
    """读取布尔热参数（缺失时回落 config 默认值）。"""
    try:
        values, _ = runtime_params.read()
    except Exception:
        values = {}
    value = values.get(key)
    if value is None:
        value = getattr(config, key, 1 if default else 0)
    try:
        return int(_num(value)) != 0
    except (TypeError, ValueError):
        return default


ENGINE_SOURCE = ROOT / "engine.py"
HTML_PATH = ROOT / "dashboard.html"
PORT = 8766
MARKET_SECONDS = 300
JSONL_EVENT_FILES = 6   # /api/state 事件只读最近 N 个数据包，避免越跑越慢


# ---------- Engine 进程管理 ----------
def _pid_alive(pid):
    """检查进程存活（跨平台）。Windows 用 ctypes，避免拉起 tasklist 黑窗。"""
    if not pid or pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return exit_code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _test_mode():
    """引擎是否因下单余额不足处于 TEST（纸面）模式（引擎落盘的标志文件）。"""
    try:
        return (Path(config.DATA_DIR) / "test_mode.flag").exists()
    except OSError:
        return False


def _read_engine_status():
    """返回 {"mode": str|"", "pid": int, "running": bool, "uptime": int, "test_mode": bool}。"""
    if not PID_FILE.exists():
        return {"mode": "", "pid": 0, "running": False, "uptime": 0,
                "test_mode": _test_mode()}
    try:
        info = json.loads(PID_FILE.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0))
        mode = info.get("mode", "")
        started_at = int(info.get("started_at", 0))
        alive = _pid_alive(pid)
        if not alive:
            # 只读判断：pidfile 由 run.py 自己写/清理，这里不删，避免竞态误删
            return {"mode": "", "pid": 0, "running": False, "uptime": 0,
                    "test_mode": _test_mode()}
        return {
            "mode": mode,
            "pid": pid,
            "running": True,
            "uptime": max(0, int(time.time()) - started_at),
            "test_mode": _test_mode(),
        }
    except (json.JSONDecodeError, ValueError, OSError):
        return {"mode": "", "pid": 0, "running": False, "uptime": 0,
                "test_mode": _test_mode()}


def _read_risk():
    """读 DryX 风控状态（跨日自动清零）· 实盘/纸面各用独立账本。"""
    from datetime import date as _dc
    today = _dc.today().isoformat()
    risk_file = ROOT / "data" / ("dryx_risk_live.json"
                                 if _read_engine_status()["mode"] == "live"
                                 else "dryx_risk.json")
    default = {
        "date": today, "target_usd": 1.0, "limit_usd": 20.0,
        "today_cost": 0.0, "today_pnl": 0.0, "trades": 0, "tripped": False,
        "tripped_at": None, "last_updated": None, "days_reset": False,
    }
    if not risk_file.exists():
        return default
    try:
        data = json.loads(risk_file.read_text(encoding="utf-8"))
        reset = data.get("date") != today
        if reset:
            default["days_reset"] = True
            # 连输计数跨日保留（引擎也不再清零），不能因日期判断被抹掉
            for k, v in data.items():
                if k.endswith("_loss_streak"):
                    default[k] = v
            return default
        for k, v in default.items():
            data.setdefault(k, v)
        # 加派生字段（以“当日已实现亏损”为口径）
        loss = max(0.0, -data.get("today_pnl", 0.0))
        limit = data.get("limit_usd", 20.0)
        data["today_loss"] = round(loss, 4)
        data["progress_pct"] = round(loss / max(0.01, limit) * 100, 1)
        data["remaining"] = round(max(0.0, limit - loss), 4)
        return data
    except (json.JSONDecodeError, OSError):
        return default


def _kill_engine():
    """杀掉当前跑的 engine（如果有）。"""
    st = _read_engine_status()
    if not st["running"]:
        return True
    pid = st["pid"]
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 15)
            time.sleep(0.5)
            os.kill(pid, 9)
        # 等 pidfile 被 run.py 清掉；不行就自己清
        for _ in range(10):
            time.sleep(0.3)
            if not _pid_alive(pid):
                break
        if PID_FILE.exists():
            try:
                info = json.loads(PID_FILE.read_text())
                if int(info.get("pid", 0)) == pid:
                    PID_FILE.unlink(missing_ok=True)
            except Exception:
                pass
        return not _pid_alive(pid)
    except Exception as exc:
        return False


def _start_engine(mode):
    """启动指定 mode 的 engine（run.py 会处理互斥）。"""
    mode = mode.lower()
    if mode not in ("dryx", "live"):
        return False, f"未知 mode: {mode}"

    # 先确保异 mode 已停
    _kill_engine()
    time.sleep(0.5)

    # 准备 env
    env = os.environ.copy()
    env["BAZHU_MODE"] = mode
    env.setdefault("PYTHONIOENCODING", "utf-8")

    cmd = [PYTHON, "-u", str(ROOT / "run.py"), "--mode", mode]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000 if sys.platform == "win32" else 0,  # CREATE_NO_WINDOW
        )
        # 等 pidfile 落盘
        for _ in range(30):
            time.sleep(0.2)
            st = _read_engine_status()
            if st["running"] and st["mode"] == mode:
                return True, f"pid={st['pid']}"
        proc.kill()
        return False, "进程启动后 pidfile 未出现（可能端口/数据目录被占用）"
    except FileNotFoundError:
        return False, f"找不到 Python: {PYTHON}"
    except Exception as exc:
        return False, str(exc)


# ---------- 状态解析 ----------

STATUS_RE = re.compile(
    r"\[(?P<slug>[^\]]+)\] t=\s*(?P<t>[\d.]+)s up=(?P<up>[\d.]+) down=(?P<down>[\d.]+) "
    r"\| up_sh=(?P<ups>[\d.]+) dn_sh=(?P<dns>[\d.]+) cost=(?P<cost>[\d.]+) "
    r"locks=(?P<locks>\d+) grid=(?P<grid>\d+)(?P<stop> STOPPED)?")

EVENT_LABEL = {
    "taker_buy": "买入", "maker_lock": "挂锁", "lock_fill": "锁成交",
    "stop": "停手", "settle": "结算", "cancel_lock": "撤锁",
    "dryx_cross": "交叉", "ask_high": "新高", "ask_low": "新低",
    "dryx_maker_placed": "挂0.95", "dryx_maker_fill": "0.95成交",
    "dryx_gapcross": "长间隔上穿", "dryx_gapcross_hedge_placed": "长间隔对冲",
    "dryx_start_edge": "开盘偏离",
    "manual_order": "手工指令", "manual_fill": "手工成交",
    "manual_maker": "手工挂单", "manual_taker": "手工买入",
}


def _tail(path, n):
    """只读文件末尾一段（最多 4MB），避免 readlines 整个大日志。"""
    if not path.exists():
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            block = min(size, 4 * 1024 * 1024)
            fh.seek(size - block)
            data = fh.read().decode("utf-8", errors="replace")
        lines = data.splitlines()
        if block < size and lines:
            lines = lines[1:]   # 首行可能被截断，丢弃
        return lines[-n:]
    except OSError:
        return []


# ---------- 短期响应缓存（消除高频轮询的重复读盘与 GIL 争抢，避免浮窗被挤超时） ----------
_T_CACHE = {}


def _tcache(key, ttl, producer):
    """ttl 秒内复用 producer() 的结果。多线程下可能重复计算，但无副作用。
    看板每秒轮询 /api/state、/api/series 时，命中缓存可把 5–7s 的读盘降到 <1ms，
    腾出新能让用户打开的历史场浮窗 /api/series?slug=... 快速完成。"""
    now = time.time()
    ent = _T_CACHE.get(key)
    if ent is not None and now - ent[0] < ttl:
        return ent[1]
    val = producer()
    _T_CACHE[key] = (now, val)
    if len(_T_CACHE) > 256:
        _T_CACHE.clear()
    return val


def _status_cross_counts():
    """按 slug 统计今日各市场 Up/Down 中价交叉次数（从逐秒 status 回推）。

    预测单模式下引擎早先未写 dryx_cross 事件，列表里的 crosses 恒为 0；
    取不到事件时用本统计兜底（与引擎同口径：严格反向穿越，diff==0 不改变符号）。
    """
    def produce():
        out = {}
        try:
            paths = sorted(jsonl_paths(), key=lambda p: p.name)
        except OSError:
            paths = jsonl_paths()
        today = time.strftime("%Y%m%d", time.localtime())
        paths = [p for p in paths if today in p.name]
        for path in paths:
            try:
                handle = open(path, encoding="utf-8", errors="replace")
            except OSError:
                continue
            prev = {}
            with handle:
                for line in handle:
                    if '"status"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("event") != "status":
                        continue
                    slug = rec.get("slug")
                    u, d = rec.get("up"), rec.get("down")
                    if not slug or u is None or d is None:
                        continue
                    diff = float(u) - float(d)
                    s = 1 if diff > 0 else (-1 if diff < 0 else 0)
                    if s == 0:
                        continue
                    ps = prev.get(slug)
                    out.setdefault(slug, 0)
                    if ps is None:
                        prev[slug] = s
                    elif s != ps:
                        out[slug] += 1
                        prev[slug] = s
        return out
    return _tcache("status_crosses", 5.0, produce)


def _events():
    """读取最近若干个数据包（跳过逐秒 status），按时间升序返回事件。"""
    out = []
    paths = jsonl_paths()
    if not paths:
        return out
    try:
        paths = sorted(paths, key=lambda path: path.stat().st_mtime)[-JSONL_EVENT_FILES:]
    except OSError:
        paths = paths[-JSONL_EVENT_FILES:]
    for path in paths:
        # 只读文件尾部：旧版单文件已 10MB+，全量解析会拖慢并占住 GIL
        for line in _tail(path, 40000):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("event") == "status":
                continue   # 每秒轨迹只给浮窗用，不进事件列表
            out.append(rec)
    return out


def _streak_events():
    """规则连庄专用事件流：跨日、读全文件（不受 4MB 尾部截断影响），按 mtime 缓存。"""
    def produce():
        out = []
        try:
            paths = sorted(jsonl_paths(), key=lambda p: p.stat().st_mtime)[-JSONL_EVENT_FILES:]
        except OSError:
            paths = jsonl_paths()[-JSONL_EVENT_FILES:]
        for path in paths:
            try:
                handle = open(path, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with handle:
                for line in handle:
                    if ('"settle"' not in line and '"taker_buy"' not in line
                            and '"fill"' not in line and '"manual' not in line
                            and "lead_ma_maker" not in line
                            and "_fill" not in line):
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("source") == "replay" or rec.get("event") == "status":
                        continue
                    # 平台维护/行情冻结场次：结算价不可信，不参与盈亏与连输连赢统计
                    if rec.get("invalid") or rec.get("slug") in _invalid_slugs():
                        continue
                    out.append(rec)
        return out
    return _tcache("streak_events", 20.0, produce)


def _recent_market_results(limit=40):
    """最近 N 个已收盘市场的涨跌结果（含未成交被跳过的市场）。

    结果取自每个市场最后一条 status 事件的 up 中间价：up>=0.5 记 Up（绿▲），否则 Down（红▼）。
    status 每秒落一条、与是否交易无关，因此跳过的市场同样有结果；
    已用当日 203 个有 settle 的市场交叉验证，此推断与真实 winner 100% 一致。
    读全量最近几个数据包并按 20s 缓存，避免每次轮询重扫大文件。
    """
    def produce():
        now = time.time()
        try:
            paths = sorted(jsonl_paths(), key=lambda p: p.stat().st_mtime)[-3:]
        except OSError:
            paths = jsonl_paths()[-3:]
        last = {}      # slug -> (elapsed_s, up)
        traded = set()  # 有真实成交/结算的市场
        invalid = set()  # 平台维护/行情冻结的市场（不展示涨跌结果）
        for path in paths:
            try:
                handle = open(path, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with handle:
                for line in handle:
                    if '"status"' not in line and '"settle"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("source") == "replay":
                        continue
                    slug = rec.get("slug")
                    if not slug:
                        continue
                    if rec.get("event") == "settle":
                        traded.add(slug)
                        if rec.get("invalid"):
                            invalid.add(slug)
                    elif rec.get("event") == "status":
                        elapsed = rec.get("elapsed_s")
                        up = rec.get("up")
                        if elapsed is None or up is None:
                            continue
                        prev = last.get(slug)
                        if prev is None or float(elapsed) >= prev[0]:
                            last[slug] = (float(elapsed), float(up))
        rows = []
        for slug, (elapsed, up) in last.items():
            if slug in invalid or slug in _invalid_slugs():   # 冻结场次涨跌不可信，直接跳过
                continue
            try:
                start = int(str(slug).rsplit("-", 1)[-1])
            except (ValueError, IndexError):
                continue
            end_ts = start + MARKET_SECONDS
            if end_ts > now:      # 未收盘的市场不展示
                continue
            rows.append({
                "slug": slug,
                "ts": end_ts,
                "time": _clock(end_ts),
                "winner": "Up" if up >= 0.5 else "Down",
                "traded": slug in traded,
                # 定盘可靠度：最后一条 status 的 elapsed 越接近收盘越可靠
                "full": elapsed >= MARKET_SECONDS - 20,
            })
        rows.sort(key=lambda r: r["ts"])
        return rows[-limit:]
    return _tcache("recent_results", 20.0, produce)


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clock(ts):
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "--:--:--"


# ---------- 当日实盘事件过滤 ----------

def _today_start():
    local = time.localtime()
    return time.mktime((local.tm_year, local.tm_mon, local.tm_mday,
                        0, 0, 0, 0, 0, -1))


def _is_visible_event(event):
    """看板只统计本机当日事件，排除历史回放记录。"""
    if event.get("source") == "replay":
        return False
    return _num(event.get("ts")) >= _today_start()


# ---------- DryX 实时状态 ----------
def _pending_orders(slug):
    """待成交订单：直接读执行器落盘的 live_orders.json（与引擎同一份状态）。

    旧实现按 maker_lock / lock_fill 事件累计，DryX 早已不再写这些事件，
    导致实盘挂单永远显示为空，现改为读真实在场挂单。
    """
    if not slug:
        return []
    try:
        raw = json.loads(LIVE_ORDERS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict) or item.get("status") != "live":
            continue
        if str(item.get("slug") or "") != str(slug):
            continue
        remain = _num(item.get("shares")) - _num(item.get("filled"))
        if remain <= 1e-9:
            continue
        out.append({
            "side": item.get("side"),
            "price": round(_num(item.get("price")), 4),
            "shares": round(remain, 2),
            "reason": item.get("reason") or "--",
            "order_id": str(item.get("order_id") or ""),
        })
    return out


def _mart_mult(streak_res, streak_count):
    """按当前时段阈值算连输倍投倍数（与引擎 _size_mult 同口径，仅供展示）。"""
    try:
        values, _ = runtime_params.read()
    except Exception:
        return 1
    if not int(values.get("DRYX_MART_ENABLED") or 0):
        return 1
    if not int(values.get("DRYX_MART_GLOBAL_ENABLED", 1) or 0):
        return 1
    hour = time.localtime().tm_hour
    if 8 <= hour < 12:
        key = "DRYX_MART_T1_AFTER"
    elif 12 <= hour < 16:
        key = "DRYX_MART_T2_AFTER"
    elif 16 <= hour < 20:
        key = "DRYX_MART_T3_AFTER"
    elif 20 <= hour < 24:
        key = "DRYX_MART_T4_AFTER"
    else:
        key = "DRYX_MART_T5_AFTER"
    try:
        after = int(values.get(key) or 0)
        cap = int(values.get("DRYX_MART_MAX_MULT") or 1)
    except (TypeError, ValueError):
        return 1
    if streak_res != "L":
        return 1
    return max(1, min(cap, streak_count - (after + _mart_start_shift()) + 2))


def _phase(events, slug, stopped):
    if stopped:
        return "已停手"
    slug_events = [e for e in events if e.get("slug") == slug]
    if any(e.get("event") == "taker_buy" and e.get("reason") == "reversal"
           for e in slug_events):
        return "双边波动"
    if any(e.get("event") == "taker_buy" for e in slug_events):
        return "单边持有"
    return "等待入场"


def _scan_status_rows(slug):
    """从引擎日志尾部回溯指定市场每秒的盘口中间价（用于已结算市场的轨迹浮窗）。

    只扫日志末尾 4MB，避免为已轮转的旧市场全量读取上百 MB 日志导致浮窗长时间“加载中”。
    """
    path = active_log()
    rows = []
    if not path.exists():
        return rows
    try:
        for line in _tail(path, 20000):
            if slug not in line:
                continue
            match = STATUS_RE.search(line)
            if match and match.group("slug") == slug:
                rows.append((float(match.group("t")),
                             float(match.group("up")),
                             float(match.group("down"))))
    except OSError:
        pass
    return rows


def _iter_records(path, slug):
    """逐个解析数据包里属于该市场的记录（无关行直接跳过）。
    纯数字 slug（如 1796384700）按后缀匹配真实 slug（btc-updown-5m-1796384700）。"""
    numeric = bool(slug) and str(slug).isdigit()
    suffix = ("-" + str(slug)) if numeric else None
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for line in handle:
            if slug and slug not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if slug:
                rs = rec.get("slug")
                if numeric:
                    if not (rs and rs.endswith(suffix)):
                        continue
                elif rs != slug:
                    continue
            yield rec


def _slug_records(slug):
    """该市场所属数据包里的记录：命中分档文件就只读一个文件（读取路径不做全量扫描）。"""
    for path in _slug_read_files(slug):
        for rec in _iter_records(path, slug):
            yield rec


def _status_slug_from_jsonl(path):
    """从数据包尾部找当前市场 slug（逐秒 status 的最后一条）。"""
    for line in reversed(_tail(path, 4000)):
        if '"status"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("event") == "status" and rec.get("slug"):
            return rec["slug"]
    return None


def _log_rows(slug):
    """日志回退：分档之前的数据包没有 status，只能从引擎日志尾部取。"""
    rows = []
    for line in reversed(_tail(active_log(), 8000)):
        match = STATUS_RE.search(line)
        if not match:
            continue
        if slug is None:
            slug = match.group("slug")
        if match.group("slug") != slug:
            continue
        rows.append((float(match.group("t")), float(match.group("up")),
                     float(match.group("down"))))
    rows.reverse()
    return rows


def _market_reversal(initial_side, winner):
    """反转判定：开盘首个创新高方向 与 收盘赢家 不同 → 是。"""
    if initial_side not in ("Up", "Down") or winner not in ("Up", "Down"):
        return None
    return initial_side != winner


MA_SLOPE_AFTER = 60   # 每段满该秒数后才记录实时斜率（与 v71–v80 引擎同口径）


def _calc_ma_slope(points, cross_times, asks):
    """从逐秒盘口还原均线斜率（v80 同口径）：
    分子 = 当前 lead 侧本段累计均价，分母 = 该侧开盘第一拍 mid（全场固定）。
    每段满 MA_SLOPE_AFTER 秒后开始记录；每次交叉把交叉前最后一个斜率固化成斜率1/2/…"""
    if len(points) < 2:
        return None
    init_up, init_dn = points[0][1], points[0][2]
    if not init_up or not init_dn:
        return None
    cross_secs = sorted(_num(c[0]) for c in (cross_times or []))
    snapshots = []
    current = None
    seg_sum = {1: points[0][1], 2: points[0][2]}   # 1=Up 2=Down 本段累计
    seg_n = {1: 1, 2: 1}
    seg_start = 0.0
    ci = 0
    for sec, up, dn in ((p[0], p[1], p[2]) for p in points):
        while ci < len(cross_secs) and sec >= cross_secs[ci]:
            if current is not None:
                snapshots.append(dict(current, slope_at=round(cross_secs[ci], 2)))
            seg_sum = {1: up, 2: dn}
            seg_n = {1: 1, 2: 1}
            seg_start = cross_secs[ci]
            current = None
            ci += 1
        if sec > seg_start:
            seg_sum[1] += up
            seg_sum[2] += dn
            seg_n[1] += 1
            seg_n[2] += 1
        if up > dn:
            lead, ma_now, ma_init, key = "up", seg_sum[1] / seg_n[1], init_up, 1
        elif up < dn:
            lead, ma_now, ma_init, key = "down", seg_sum[2] / seg_n[2], init_dn, 2
        else:
            continue
        if sec - seg_start < MA_SLOPE_AFTER or ma_init <= 0:
            continue
        pair = asks.get(sec)
        lead_ask = None
        if pair:
            lead_ask = pair[0] if key == 1 else pair[1]
        current = {"value": round(ma_now / ma_init, 4), "side": lead,
                   "at": sec,
                   "lead_ask": (round(float(lead_ask), 4)
                                if lead_ask is not None else None)}
    if current is None and not snapshots:
        return None
    base = max(0, len(snapshots) - 5)
    values = []
    for i, rec in enumerate(snapshots[-5:]):
        values.append({"seq": base + i + 1, "value": rec["value"],
                       "side": rec["side"], "at": rec["at"],
                       "slope_at": rec["slope_at"]})
    return {"value": (current["value"] if current else None),
            "side": (current["side"] if current else None),
            "lead_ask": (current["lead_ask"] if current else None),
            "at": (current["at"] if current else None),
            "values": values}


def _btc_off_flag():
    return Path(__file__).resolve().parent / "data" / "btc_feed.off"


def _fair_report(days=1.0):
    """运行 fair_dashboard.py 生成公允定价报告文本（edge分布/校准/fair_skip/按规则），15s 缓存。"""
    def produce():
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            r = subprocess.run(
                [sys.executable, str(ROOT / "fair_dashboard.py"), "--days", str(days)],
                cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60, env=env)
            text = r.stdout or ""
            if r.stderr:
                text += "\n" + r.stderr
            return {"ok": r.returncode == 0, "text": text, "days": days}
        except Exception as exc:
            return {"ok": False, "text": "报告生成失败: %s" % exc, "days": days}
    return _tcache("fair_report_%s" % days, 15.0, produce)


def _reverse_block_status():
    """读反向拦截开关状态（enabled 由看板切换，prev_winner 由引擎每场结算写入）。"""
    try:
        data = json.loads(REVERSE_BLOCK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {
        "enabled": bool(data.get("enabled")),
        "prev_winner": data.get("prev_winner"),
        "prev_slug": data.get("prev_slug"),
    }


def _reverse_block_set_enabled(enabled):
    """切换开关，保留引擎写入的 prev_winner/prev_slug。"""
    try:
        data = json.loads(REVERSE_BLOCK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data["enabled"] = bool(enabled)
    data.setdefault("prev_winner", None)
    data.setdefault("prev_slug", None)
    REVERSE_BLOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    REVERSE_BLOCK_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


PREDICT_FILE = ROOT / "data" / "yuce_live.json"   # yuce/5_live_inference.py 每 10s 落盘的预测快照
PRED_LOG_TPL = str(ROOT / "data" / "yuce_preds_%s.jsonl")   # 逐条预测流水（按日）


_OPEN_BASE_CACHE = {}


def _open_base(start_ts, rows=None):
    """本场开盘目标价：起点后第一条采集价（价格轨迹与预测卡片共用同一口径）。"""
    if not start_ts:
        return None
    cached = _OPEN_BASE_CACHE.get(start_ts)
    if cached is not None:
        return cached
    if rows is None:
        rows = _btc_rows(9000)
    base = None
    for rec in rows:
        try:
            ts = float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts < start_ts - 5:
            continue
        if ts > start_ts + 320:
            break
        val = rec.get("twap") or rec.get("price")
        if val:
            base = round(float(val), 2)
            break
    if base is not None:
        if len(_OPEN_BASE_CACHE) > 40:
            _OPEN_BASE_CACHE.clear()
        _OPEN_BASE_CACHE[start_ts] = base
    return base


def _current_market_start():
    """当前 5m 场次起点：优先用引擎当前市场 slug，滞后时退回墙钟对齐。"""
    now = time.time()
    slug = _status_slug_from_jsonl(active_jsonl()) or ""
    try:
        start = int(slug.rsplit("-", 1)[1])
    except (ValueError, IndexError):
        start = 0
    if start and -5 <= now - start < 300:
        return start
    return math.floor(now / 300) * 300


def _tick_price_at(ts_target, tol=4.0, rows=None):
    """取指定时刻附近最近的一条 BTC 采集价（优先 TWAP）。"""
    best = None
    for rec in (rows if rows is not None else _btc_rows(2200)):
        try:
            ts = float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        dist = abs(ts - ts_target)
        if dist <= tol and (best is None or dist < best[0]):
            best = (dist, float(rec.get("twap") or rec.get("price") or 0))
    return best[1] if best else None


def _market_prediction(start):
    """本场 t=150s 附近的那一次模型预测（每场只取一次，锁定到本场结束）。"""
    target = start + 150
    path = Path(PRED_LOG_TPL % time.strftime("%Y%m%d", time.localtime(start)))
    if not path.exists():
        return None
    rows = []
    for line in _tail(path, 1200):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = rec.get("ts")
        try:
            t = float(ts) / 1000.0
        except (TypeError, ValueError):
            continue
        if start - 5 <= t < start + 300:
            rows.append((t, rec))
    if not rows:
        return None
    after = [r for r in rows if r[0] >= target - 2]
    pick = min(after, key=lambda r: r[0]) if after else max(rows, key=lambda r: r[0])
    return pick


PRED_STATS_FILE = ROOT / "data" / "yuce_stats.json"   # 预测命中率累积（按场次记录）
_PRED_STATS_CACHE = {"at": 0.0, "data": None}


def _load_stats():
    try:
        data = json.loads(PRED_STATS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _pred_winner_map():
    """各场真实赢家：优先取结算事件里的 winner（交易所判定），无持仓场次留给价格推算。"""
    out = {}
    for e in _events():
        if e.get("event") != "settle" or e.get("invalid"):
            continue
        try:
            start = int(str(e.get("slug")).rsplit("-", 1)[1])
        except (ValueError, IndexError):
            continue
        if e.get("winner") in ("Up", "Down"):
            out[start] = e["winner"]
    return out


def _pred_accuracy(refresh=30.0):
    """预测方向命中率：每场 t=150s 的预测方向对比本场真实结果。

    与 dryx_forecast150s 的下单口径完全一致——同一份预测（第一条 offset ≥148s）、
    同一个开盘目标价（_open_base），view = pred ≥ 开盘价 ? Up : Down；
    真实结果优先用该场结算的 winner（交易所判定），无结算的场次用 t=300s
    收盘价 vs 开盘价推算（几乎平盘的不计方向）。
    """
    now = time.time()
    cached = _PRED_STATS_CACHE["data"]
    if cached is not None and now - _PRED_STATS_CACHE["at"] < refresh:
        return cached

    stats = _load_stats()
    path = Path(PRED_LOG_TPL % time.strftime("%Y%m%d", time.localtime(now)))
    dirty = False
    if path.exists():
        markets = {}
        for line in _tail(path, 30000):
            try:
                rec = json.loads(line)
                t = float(rec.get("ts")) / 1000.0
            except (ValueError, TypeError):
                continue
            start = int(math.floor(t / 300) * 300)
            off = t - start
            if off < 148 or off >= 300:
                continue        # 只取 t=150s 之后的第一条，与引擎 forecast.frozen 同口径
            prev = markets.get(start)
            if prev is None or off < prev[0]:
                markets[start] = (off, rec)

        winners = _pred_winner_map()
        rows = None
        for start, (off, rec) in markets.items():
            key = str(start)
            if "hit" in (stats.get(key) or {}):
                continue
            if now < start + 303 or now > start + 3600:   # 未收盘 / 采集已滚出缓存
                continue
            try:
                anchor = float(rec.get("price"))
                lr = float(rec.get("pred_log_return") or 0.0)
            except (TypeError, ValueError):
                continue
            if rows is None:
                rows = _btc_rows(9000)
            open_p = _open_base(start, rows)
            if open_p is None:
                continue
            close = _tick_price_at(start + 300, rows=rows)
            winner = winners.get(start)
            if winner is None:
                if close is None or abs(close - open_p) < 2.0:
                    continue    # 无结算且价格缺失/几乎平盘：不计方向
                winner = "Up" if close > open_p else "Down"
            pred = anchor * math.exp(lr * 0.5)     # t=150s → t=300s 的预测价
            view = "Up" if pred >= open_p else "Down"
            stats[key] = {
                "open": round(open_p, 2),
                "anchor": round(anchor, 2),
                "pred": round(pred, 2),
                "close": close,
                "winner": winner,
                "view": view,
                "hit": view == winner,
                "err_bps": (round((close / pred - 1) * 10000, 2)
                            if close and pred else None),
            }
            dirty = True
        if dirty:
            try:
                PRED_STATS_FILE.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    n = hit = 0
    errs = []
    for rec in stats.values():
        if "hit" not in rec:      # 旧口径残留（缺开盘价/结果）不参与统计
            continue
        n += 1
        if rec["hit"]:
            hit += 1
        if rec.get("err_bps") is not None:
            errs.append(abs(rec["err_bps"]))
    out = {"n": n, "hit": hit,
           "rate": round(hit / n * 100, 1) if n else None,
           "mae_bps": round(sum(errs) / len(errs), 2) if errs else None}
    _PRED_STATS_CACHE["data"] = out
    _PRED_STATS_CACHE["at"] = now
    return out


def _forecast_tier(mag):
    """预测涨跌幅分档展示；现仅作展示——下单统一由 60–290s 逐 10s 预测门控 TRADE 接管。"""
    def _f(name, default):
        try:
            return float(getattr(config, name, default))
        except (TypeError, ValueError):
            return float(default)

    strong = _f("DRYX_FORECAST150S_STRONG_PCT", 0.3)
    weak = _f("DRYX_FORECAST150S_WEAK_PCT", 0.1)
    if mag >= strong:
        tier = "强档 (≥0.3%)"
    elif mag >= weak:
        tier = "中档 (0.1%–0.3%)"
    else:
        tier = "弱档 (<0.1%)"
    return tier, "不按幅度下单；仅 60–290s 逐 10s 预测门控 TRADE 时 taker 5 份"


def _early_preds(start):
    """本场 t=60–290s 的逐 10s 预测（折算到 t=300s 的价格），供看板「早段预测」块展示。"""
    path = Path(PRED_LOG_TPL % time.strftime("%Y%m%d", time.localtime(start)))
    if not path.exists():
        return []
    rows = {}
    for line in _tail(path, 1200):
        try:
            rec = json.loads(line)
            t = float(rec.get("ts")) / 1000.0
        except (ValueError, TypeError):
            continue
        if not (start - 5 <= t < start + 300):
            continue
        off = t - start
        label = int(round(off / 10.0)) * 10     # ts 略早于整点（约 59.6s 归入 60s 档）
        if label < 60 or label > 290:
            continue
        try:
            anchor = float(rec.get("price"))
            lr = float(rec.get("pred_log_return") or 0.0)
        except (TypeError, ValueError):
            continue
        pred = anchor * math.exp(lr * (300.0 - off) / 300.0)
        item = {
            "offset_s": label,
            "pred_price": round(pred, 2),
            "gate": rec.get("gate_decision") or "",
            "reason": rec.get("rejection_reason") or "",
        }
        prev = rows.get(label)
        if prev is None or abs(off - label) < prev[0]:
            rows[label] = (abs(off - label), item)
    return [rows[k][1] for k in sorted(rows)]


def _predict_snapshot():
    """看板「预测」卡片数据：t=150s 取一次模型预测，预测本场 t=300s 的价格。"""
    now = time.time()
    start = _current_market_start()
    elapsed = now - start
    out = {"ok": True,
           "open_price": _open_base(start),
           "elapsed": round(elapsed, 1),
           "pred_at_s": 150,
           "model": "xgb_v4",
           "early": _early_preds(start)}

    if elapsed < 150:
        out["phase"] = "wait"
        out["wait_s"] = int(math.ceil(150 - elapsed))
        out["accuracy"] = _pred_accuracy()
        return out

    pick = _market_prediction(start)
    if pick is None:
        out["phase"] = "pending"
        out["accuracy"] = _pred_accuracy()
        return out

    ts, rec = pick
    try:
        anchor = float(rec.get("price"))
        lr = float(rec.get("pred_log_return") or 0.0)
    except (TypeError, ValueError):
        out["phase"] = "pending"
        out["accuracy"] = _pred_accuracy()
        return out
    # 模型视界 300s，需 150s：对数收益按时间线性折算
    p150 = round(anchor * math.exp(lr * 0.5), 2)
    out.update({
        "phase": "ready",
        "pred_price_150s": p150,
        "pred_price_5m": rec.get("pred_price_5m"),
        "price_at_pred": round(anchor, 2),
        "pred_log_return": lr,
        "pred_bps": round(lr * 10000, 3),
        "pred_at": time.strftime("%H:%M:%S", time.localtime(ts)),
        "pred_offset_s": round(ts - start, 1),
        "should_trade": bool(rec.get("should_trade")),
        "gate_decision": rec.get("gate_decision") or "",
        "rejection_reason": rec.get("rejection_reason") or "",
        "age_s": round(now - ts, 1),
    })
    if out.get("open_price"):
        out["delta_pct"] = round((p150 / out["open_price"] - 1) * 100, 3)
        out["view"] = "long" if p150 >= out["open_price"] else "short"
        out["pred_gap_usd"] = round(p150 - float(out["open_price"]), 2)
        out["abs_delta_pct"] = round(abs(out["delta_pct"]), 3)
        out["tier_label"], out["action_label"] = _forecast_tier(out["abs_delta_pct"])
    out["accuracy"] = _pred_accuracy()
    return out


def _btc_path():
    return (Path(__file__).resolve().parent / "data"
            / ("btc_ticks_%s.jsonl" % time.strftime("%Y%m%d")))


def _btc_rows(limit=1500):
    path = _btc_path()
    if not path.exists():
        return []
    out = []
    for line in _tail(path, limit):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


_BTC_MAP_STATE = {}  # slug -> {"center": 纵轴中心价, "half": 半区间, "at": 上次更新时刻}


def _btc_curve(start_ts, slug=None, rows=None):
    """把 BTC TWAP 映射到 0–1：开盘（0s）TWAP 固定落在纵轴 0.5，作为本场目标价基准；
    后续曲线围绕该基准波动，纵轴半区间按窗口内偏离幅度自适应缩放，永远不越出 0–1。
    rows 可传入已读好的采集行，避免重复读盘。返回 (映射表, 开盘基准价, 半区间)。"""
    if not start_ts:
        return {}, None, None
    if rows is None:
        rows = _btc_rows()
    pts = []
    for rec in rows:
        ts = float(rec.get("ts") or 0)
        twap = rec.get("twap")
        if twap is None or ts < start_ts - 5:
            continue
        sec = int(ts - start_ts)
        if 0 <= sec <= 320:
            pts.append((sec, ts, float(twap)))
    if not pts:
        return {}, None, None
    pts.sort(key=lambda p: (p[0], p[1]))   # 回溯补写的采样在文件末尾，按秒/时刻重排
    base = _open_base(start_ts, rows)      # 与「预测」卡片同一口径
    if base is None:
        base = pts[0][2]                   # 开盘/接入点 TWAP = 目标价（固定在 0.5）
    max_dev = max(abs(twap - base) for _, _, twap in pts)
    floor = float(getattr(config, "DRYX_BTC_MIN_HALF_USD", 8.0)) or 8.0
    pad = float(getattr(config, "DRYX_BTC_ADAPT_PAD", 1.35)) or 1.35
    target_half = max(floor, max_dev * pad)
    key = slug or ""
    state = _BTC_MAP_STATE.get(key)
    now = time.time()
    if state is None:
        half = target_half
    else:
        # 平滑跟随：扩区间快、收区间慢，避免整条曲线来回跳
        dt = min(5.0, max(0.0, now - state["at"]))
        kh = 1 - math.exp(-dt * (1.8 if target_half > state["half"] else 0.4))
        half = state["half"] + (target_half - state["half"]) * kh
    # 硬约束：窗口内跟目标价的最大偏离落进 0.05–0.95，永不贴边、永不越界
    if max_dev > half * 0.9:
        half = max_dev / 0.9
    if len(_BTC_MAP_STATE) > 60:
        _BTC_MAP_STATE.clear()
    _BTC_MAP_STATE[key] = {"half": half, "at": now}
    out = {}
    for sec, _ts, twap in pts:
        y = 0.5 + (twap - base) / (2 * half)
        out[sec] = round(min(1.0, max(0.0, y)), 4)
    if pts[0][0] <= 2:
        out[0] = 0.5                       # 0s 目标价锚点，必须正好在 0.5
    return out, base, half


def _pred_path(start_ts, base, half):
    """本场每 10s 一次的模型预测（预测 10s 后价格），映射到 0–1 供轨迹图叠加青线。

    青线画在「预测发生时刻」，值取 10s 后的预判价，因此同一时刻青线领先黄线 10s。
    """
    if not (start_ts and base and half):
        return []
    path = Path(PRED_LOG_TPL % time.strftime("%Y%m%d", time.localtime(start_ts)))
    if not path.exists():
        return []
    out = []
    for line in _tail(path, 4000):
        try:
            rec = json.loads(line)
            t = float(rec.get("ts")) / 1000.0
            anchor = float(rec.get("price"))
            lr = float(rec.get("pred_log_return") or 0.0)
        except (ValueError, TypeError):
            continue
        if not (start_ts <= t < start_ts + 300):
            continue
        # 模型视界 300s，按时间线性折算到 10s
        usd = anchor * math.exp(lr * (10.0 / 300.0))
        y = 0.5 + (usd - base) / (2 * half)
        # 落点取「预测所指的时刻」（预测时刻 +10s），末点才能追上黄线当前位
        sec = min(300.0, round(t - start_ts + 10.0, 1))
        out.append([sec, round(min(1.0, max(0.0, y)), 4), round(usd, 2)])
    if not out:
        return []
    # 第一拍与开盘目标价对齐（青线从 0s / 0.5 出发）
    out.insert(0, [0, 0.5, round(base, 2)])
    out.sort(key=lambda p: p[0])
    dedup = {}
    for p in out:
        dedup[p[0]] = p
    return [dedup[k] for k in sorted(dedup)]


def _btc_status():
    flag = _btc_off_flag()
    rows = _btc_rows(3)
    last = rows[-1] if rows else {}
    age = (round(time.time() - float(last["ts"]), 1)
           if last.get("ts") else None)
    alive = False
    if age is not None and age < 10:
        alive = True
    else:
        try:
            sock = socket.create_connection(("127.0.0.1", 8767), timeout=0.5)
            sock.close()
            alive = True
        except OSError:
            alive = False
    return {"enabled": not flag.exists(), "alive": alive,
            "price": last.get("price"), "twap": last.get("twap"),
            "age": age}


def build_series(slug=None):
    """盘口中间价轨迹（横轴 0-300 秒，纵轴 0-1）。
    默认当前市场；给定 slug 时回溯该历史市场的轨迹。
    轨迹优先取数据包里的逐秒 status（按 slug 只读一个数据包）；
    分档之前的旧市场没有 status，回退扫描引擎日志。"""
    target = (slug or "").strip() or None
    if not target:
        target = _status_slug_from_jsonl(active_jsonl())
    if not target:
        for line in reversed(_tail(active_log(), 8000)):
            match = STATUS_RE.search(line)
            if match:
                target = match.group("slug")
                break
    start_ts = None
    per_sec = {}
    asks = {}
    buys = []
    flats = []
    ask_high = None
    ask_low = None
    cross_times = []
    if target:
        try:
            start_ts = int(target.rsplit("-", 1)[1])
        except (ValueError, IndexError):
            start_ts = None
        for rec in _slug_records(target):
            ev = rec.get("event")
            if ev == "status":
                sec = rec.get("elapsed_s")
                if sec is not None:
                    sec = int(_num(sec, -1))
                    if 0 <= sec <= MARKET_SECONDS and sec not in per_sec:
                        per_sec[sec] = [sec, round(_num(rec.get("up")), 4),
                                        round(_num(rec.get("down")), 4)]
                        if rec.get("up_ask") is not None and rec.get("down_ask") is not None:
                            asks[sec] = (_num(rec.get("up_ask")),
                                         _num(rec.get("down_ask")))
                continue
            if ev == "dryx_cross":
                # 引擎逐拍判定的权威交叉记录（与列表页“交叉次数”同源）
                ct = rec.get("elapsed_s")
                if ct is None and start_ts is not None:
                    ct = float(rec.get("ts") or 0) - start_ts
                if ct is not None:
                    cross_times.append([round(float(ct), 2), rec.get("cross_side")])
                continue
            if ev == "ask_high":
                val = _num(rec.get("ask"))
                if val > 0 and (ask_high is None or val > ask_high[0]):
                    ask_high = (val, rec.get("side"), _num(rec.get("elapsed_s")))
                continue
            if ev == "ask_low":
                val = _num(rec.get("ask"))
                if val > 0 and (ask_low is None or val < ask_low[0]):
                    ask_low = (val, rec.get("side"), _num(rec.get("elapsed_s")))
                continue
            if ev == "dryx_lead_flat":
                # 领先方横盘命中（tick 级监测，供轨迹琥珀色菱形标记）
                ft = rec.get("elapsed_s")
                if ft is None and start_ts is not None:
                    ft = float(rec.get("ts") or 0) - start_ts
                if ft is not None:
                    flats.append([round(float(ft), 2), rec.get("side"),
                                  _num(rec.get("price")), rec.get("ticks")])
                continue
            if ev not in ("taker_buy", "lock_fill", "dryx_zero_cross_fill",
                          "dryx_maker_fill", "dryx_cross9_hedge_fill",
                          "dryx_zc_hedge_fill", "dryx_gapcross",
                          "dryx_open_dn69_fill", "dryx_open_dn69_hedge_fill"):
                continue
            elapsed = rec.get("elapsed_s")
            if elapsed is None and start_ts is not None:
                elapsed = float(rec.get("ts") or 0) - start_ts
            if elapsed is None:
                continue
            buys.append([round(float(elapsed), 1), rec.get("price"),
                         rec.get("shares"), rec.get("side")])
        buys.sort(key=lambda b: b[0])
        cross_times.sort(key=lambda c: c[0])
        if not per_sec:
            # 旧市场（分档前）没有逐秒 status：回退引擎日志
            rows = _log_rows(target) if not slug else _scan_status_rows(target)
            for elapsed, up, down in rows:
                sec = int(elapsed)
                if 0 <= sec <= MARKET_SECONDS and sec not in per_sec:
                    per_sec[sec] = [sec, round(up, 4), round(down, 4)]
    points = [per_sec[key] for key in sorted(per_sec)]
    if not cross_times and points:
        # 预测单模式早先未写 dryx_cross 事件：从逐秒 status 轨迹回推交叉点（同引擎口径）
        _prev = None
        for pt in points:
            _d = float(pt[1]) - float(pt[2])
            _s = 1 if _d > 0 else (-1 if _d < 0 else 0)
            if _s == 0:
                continue
            if _prev is not None and _s != _prev:
                cross_times.append([float(pt[0]), "down" if _prev > 0 else "up"])
            _prev = _s
    btc_rows = _btc_rows(9000)   # 250ms 采样，约覆盖最近 37 分钟
    btc_map, btc_base, btc_half = _btc_curve(start_ts, target, btc_rows)
    if btc_map:
        for pt in points:
            pt.append(btc_map.get(int(pt[0])))
    ma_slope = _calc_ma_slope(points, cross_times, asks)
    edge0 = (round(abs(points[0][1] - 0.5), 4) if points else None)
    out = {"slug": target,
           "points": points,
           "buys": buys,
           "flats": flats,
           "cross_times": cross_times,
           "btc_base": round(btc_base, 2) if btc_base is not None else None,
           "preds": _pred_path(start_ts, btc_base, btc_half),
           "ask_high": ({"value": round(ask_high[0], 3), "side": ask_high[1],
                         "at": round(ask_high[2], 1)} if ask_high else None),
           "ask_low": ({"value": round(ask_low[0], 3), "side": ask_low[1],
                        "at": round(ask_low[2], 1)} if ask_low else None),
           "edge0": edge0,
           "ma_slope": ma_slope}
    if not (slug or "").strip() and btc_rows:
        # 仅当前场返回实时 BTC 价，供图上亮点旁的实时价格标签使用
        last = btc_rows[-1]
        out["btc_price"] = last.get("price")
        out["btc_twap"] = last.get("twap")
    return out


def build_state():
    log_path = active_log()
    lines = _tail(log_path, 800)

    match = None
    for line in reversed(lines):
        match = STATUS_RE.search(line)
        if match:
            break

    events = [event for event in _events() if _is_visible_event(event)]
    # 规则连赢/连输跨日续算：独立事件流，不按当日过滤、不受尾部截断影响
    streak_events = _streak_events()
    # 今日盈亏/胜率/成本统计走全量事件流：_events() 每文件只读最后 4MB，大文件头部场次会被
    # 截断丢弃，导致今日盈亏忽高忽低（漏掉盈利→偏低，漏掉亏损→偏高）。_streak_events 全量读无此问题。
    today_full = [e for e in streak_events
                  if e.get("source") != "replay"
                  and _num(e.get("ts")) >= _today_start()]
    settles = [e for e in today_full if e.get("event") == "settle"]
    streak_settles = [e for e in streak_events if e.get("event") == "settle"]
    settled_pnl = sum(_num(e.get("pnl")) for e in settles)
    wins = sum(1 for e in settles if _num(e.get("pnl")) > 0)
    today = time.strftime("%Y-%m-%d", time.localtime())
    today_pnl = sum(_num(e.get("pnl")) for e in settles
                    if _clock(e.get("ts")) and
                    time.strftime("%Y-%m-%d", time.localtime(_num(e.get("ts")))) == today)
    # 今日 taker / maker 累计名义金额（taker_buy 和 order_fill 是同一笔的两份事件，只算 taker_buy 避免重复）
    today_taker_cost = sum(
        _num(e.get("price")) * _num(e.get("shares"))
        for e in today_full
        if e.get("event") == "taker_buy"
        and time.strftime("%Y-%m-%d", time.localtime(_num(e.get("ts")))) == today
    )
    today_maker_cost = sum(
        _num(e.get("cost"))
        for e in today_full
        if e.get("event") == "dryx_maker_fill"
        and time.strftime("%Y-%m-%d", time.localtime(_num(e.get("ts")))) == today
    )
    # 当前连赢 / 连输：按结算时间正序回溯最近一段同向结果（pnl=0 视为中断重置）
    # 供看板展示，后续订单逻辑可直接复用 session.streak_res / session.streak
    streak_res, streak_count = None, 0
    for e in sorted(settles, key=lambda x: _num(x.get("ts"))):
        pnl_v = _num(e.get("pnl"))
        res = "W" if pnl_v > 1e-9 else ("L" if pnl_v < -1e-9 else None)
        if res is None:
            streak_res, streak_count = None, 0
        elif res == streak_res:
            streak_count += 1
        else:
            streak_res, streak_count = res, 1

    # 各规则当前连庄：每场按首个成交事件归因；该规则未参与的场次直接跳过。
    fill_rules = {
        "taker_buy": None,
        "dryx_x25_fill": "dryx_dual25", "dryx_x25_hedge_fill": "dryx_dual25",
        "dryx_dipbuy_fill": "dryx_dipbuy", "dryx_dipbuy_hedge_fill": "dryx_dipbuy",
        "dryx_zero_cross_fill": "dryx_zero_cross",
        "dryx_cross10m_fill": "dryx_cross10m", "dryx_cross10m_hedge_fill": "dryx_cross10m",
        "dryx_open_dn69_fill": "dryx_open_dn69",
        "dryx_open_dn69_hedge_fill": "dryx_open_dn69",
        "dryx_forecast150s_fill": "dryx_forecast150s",
        "manual_taker": "manual", "manual_fill": "manual", "manual_order": "manual",
    }
    market_rules = {}
    first_fill = {}
    for e in streak_events:
        slug = e.get("slug")
        if not slug:
            continue
        kind = e.get("event")
        if kind == "dryx_lead_ma_maker":
            market_rules.setdefault(slug, set()).add("dryx_lead_ma")
        if kind in fill_rules:
            rule = fill_rules[kind] or str(e.get("reason") or kind)
        elif kind == "dryx_maker_fill":
            rule = ("dryx_lead_ma" if "dryx_lead_ma" in market_rules.get(slug, set())
                    else "dryx_maker_fill")
        else:
            continue
        # 手工单只用于并仓判断，不参与归因：整场按首个「自动规则」成交归属。
        # 否则先手动建仓的场次会被整场记到 manual 后丢弃，自动规则的真实盈亏就漏统计。
        if rule == "manual" or rule.startswith("manual_"):
            continue
        market_rules.setdefault(slug, set()).add(rule)
        ts = _num(e.get("ts"))
        if slug not in first_fill or ts < first_fill[slug][0]:
            first_fill[slug] = (ts, rule)

    streak_by_rule = {}
    for e in sorted(streak_settles, key=lambda x: _num(x.get("ts"))):
        first = first_fill.get(e.get("slug"))
        if first is None:
            continue
        rule = first[1]
        pnl_v = _num(e.get("pnl"))
        res = "W" if pnl_v > 1e-9 else ("L" if pnl_v < -1e-9 else None)
        current = streak_by_rule.get(rule)
        if res is None:
            streak_by_rule[rule] = {"rule": rule, "res": None, "count": 0}
        elif current is not None and current["res"] == res:
            current["count"] += 1
        else:
            streak_by_rule[rule] = {"rule": rule, "res": res, "count": 1}
    rule_streaks = sorted(
        (row for row in streak_by_rule.values()
         if row["count"] >= 1 and row["rule"] != "manual"
         and not row["rule"].startswith("manual_")),
        key=lambda row: row["rule"])

    # 独立倍率规则始终输出当前倍率（含默认1倍）；无倍率机制的规则不输出。
    # BURST/EDGECROSS 输1场起倍；CROSS20/OPEN60/LATE15/CROSS15/JUMP 连输2场起倍；STABLE 连输3场起倍。
    risk_state = _read_risk()
    independent_mults = {
        "dryx_burst": ("burst_loss_streak", 0),
        "dryx_edgecross": ("edgecross_loss_streak", 0),
        "dryx_cross20": ("cross20_loss_streak", 1),
        "dryx_stable": ("stable_loss_streak", 2),
        "dryx_open60": ("open60_loss_streak", 1),
        "dryx_late15": ("late15_loss_streak", 1),
        "dryx_cross15": ("cross15_loss_streak", 1),
        "dryx_jump": ("jump_loss_streak", 1),
        "dryx_lead_ma_rev": ("leadmarev_loss_streak", 0),
        "dryx_early_edge": ("earlyedge_loss_streak", 0),
        "dryx_open_dn20": ("opendn20_loss_streak", 1),
    }
    _mart_shift = _mart_start_shift()
    for row in rule_streaks:
        spec = independent_mults.get(row["rule"])
        if spec is None:
            continue
        field, after = spec
        # 规则名后缀：连输 N 场开始倍投（与引擎 _size_mult 起倍阈值同口径：
        # streak 达到 after+shift+1 时倍数首次 >1）
        row["rule_display"] = f"{row['rule']}({after + _mart_shift + 1})"
        streak = int(_num(risk_state.get(field)))
        mult = max(1, streak + 1 - after - _mart_shift)
        if row["rule"] == "dryx_burst" and not _flag_enabled("DRYX_BURST_MART_ENABLED"):
            mult = 1
        row["mult"] = mult

    # 独立倍率规则的连庄与倍率同源：按该规则「自身成交过」的场次统计，
    # 而不是按整场首个成交归因。否则该规则在他人归因场次里的亏损会被跳过，
    # 出现卡片显示连赢、倍率却按连输起倍的矛盾。
    own_slugs = {rule: set() for rule in independent_mults}
    for e in streak_events:
        if e.get("event") != "taker_buy":
            continue
        rule = str(e.get("reason") or "")
        slug = e.get("slug")
        if rule in own_slugs and slug:
            own_slugs[rule].add(slug)
    own_streaks = {}
    for e in sorted(streak_settles, key=lambda x: _num(x.get("ts"))):
        slug = e.get("slug")
        pnl_v = _num(e.get("pnl"))
        res = "W" if pnl_v > 1e-9 else ("L" if pnl_v < -1e-9 else None)
        for rule, slugs in own_slugs.items():
            if slug not in slugs:
                continue
            current = own_streaks.get(rule)
            if res is None:
                own_streaks[rule] = {"rule": rule, "res": None, "count": 0}
            elif current is not None and current["res"] == res:
                current["count"] += 1
            else:
                own_streaks[rule] = {"rule": rule, "res": res, "count": 1}
    merged = {row["rule"]: row for row in rule_streaks}
    for rule, own in own_streaks.items():
        if own["count"] < 1:
            merged.pop(rule, None)
            continue
        row = merged.setdefault(rule, {"rule": rule})
        row["res"] = own["res"]
        row["count"] = own["count"]
    rule_streaks = sorted(merged.values(), key=lambda row: row["rule"])

    # 未激活（开关关闭）的规则不在连赢/连输里显示；预测单模式下只展示预测单 + 放行规则
    enabled_map = _enabled_rule_map()
    _fo_only = int(getattr(config, "DRYX_FORECAST_ONLY", 0) or 0)
    _extra_allow = {"dryx_%s" % str(x).strip().lower()
                    for x in (getattr(config, "DRYX_FORECAST_EXTRA_RULES", []) or [])}
    _active_allow = _extra_allow | {"dryx_forecast150s"}
    engine_rules = _engine_rule_names()
    rule_streaks = [row for row in rule_streaks
                    if enabled_map.get(row["rule"], not _fo_only)
                    and (not _fo_only or row["rule"] in _active_allow)
                    and (engine_rules is None or row["rule"] in engine_rules)]
    for row in rule_streaks:
        pause_wins = RULE_PAUSE_WINDOWS.get(row["rule"])
        if pause_wins:
            row["pause"] = "，".join(pause_wins)
            row["paused_now"] = _pause_active_now(pause_wins)
        plan = RULE_PLAN.get(row["rule"])
        if plan:
            row["plan_tag"] = plan[0]
            row["plan_note"] = plan[1]

    # 当日出现过的全部市场（含从未成交、没有 settle 事件的场次）
    status_crosses = _status_cross_counts()
    seen = {}
    for e in events:
        slug = e.get("slug")
        if not slug:
            continue
        info = seen.setdefault(slug, {"ts": 0.0, "crosses": 0,
                                      "initial_side": None, "initial_ts": None})
        ts = _num(e.get("ts"))
        if ts >= info["ts"]:
            info["ts"] = ts
        # 初始方向：该市场最早一次 ask 创新高的一侧（与 v80 同口径，供“反转”列判定）
        if e.get("event") == "ask_high" and e.get("side") in ("Up", "Down"):
            if info["initial_ts"] is None or ts < info["initial_ts"]:
                info["initial_ts"] = ts
                info["initial_side"] = e.get("side")
        if e.get("event") == "dryx_cross":
            info["crosses"] += 1

    settle_rows = []
    settle_slugs = set()
    for e in settles:
        slug = e.get("slug")
        settle_slugs.add(slug)
        initial_side = (seen.get(slug) or {}).get("initial_side")
        ev_crosses = (seen.get(slug) or {}).get("crosses", 0)
        settle_rows.append({
            "ts": _num(e.get("ts")),
            "time": _clock(e.get("ts")), "slug": slug,
            "winner": e.get("winner"), "initial_side": initial_side,
            "pnl": e.get("pnl"),
            "cost": e.get("cost"),
            "grid": e.get("grid_adds"),
            "reversal": _market_reversal(initial_side, e.get("winner")),
            "stopped": e.get("stopped"),
            "crosses": ev_crosses if ev_crosses else status_crosses.get(slug, 0),
            "idle": False,
        })
    # 无成交市场：日志里出现过但从未结算，按 成本 0 / 盈亏 0 展示
    for slug, info in seen.items():
        if slug in settle_slugs:
            continue
        # 时间列用市场结束时间（slug 尾部时间戳 + 300s），比最后一条日志更准确
        try:
            end_ts = float(int(str(slug).rsplit("-", 1)[-1])) + 300
        except (ValueError, IndexError):
            end_ts = info["ts"]
        settle_rows.append({
            "ts": end_ts, "time": _clock(end_ts), "slug": slug,
            "winner": "—", "initial_side": info.get("initial_side"),
            "pnl": 0.0, "cost": 0.0,
            "grid": 0, "reversal": None, "stopped": False,
            "crosses": info["crosses"] or status_crosses.get(slug, 0), "idle": True,
        })
    settle_rows.sort(key=lambda row: row["ts"], reverse=True)

    market = None
    pending = []
    if match:
        slug = match.group("slug")
        elapsed = _num(match.group("t"))
        up_mid = _num(match.group("up"))
        dn_mid = _num(match.group("down"))
        up_sh = _num(match.group("ups"))
        dn_sh = _num(match.group("dns"))
        cost = _num(match.group("cost"))
        stopped = bool(match.group("stop"))
        mtm = up_sh * up_mid + dn_sh * dn_mid
        # 保底成本：两份对等持仓中每份"必定兑付"的成本，<1 才是锁定盈利
        hedge_units = min(up_sh, dn_sh)
        floor_cost = round(cost / hedge_units, 4) if hedge_units > 0 else None
        market = {
            "slug": slug,
            "elapsed": round(elapsed, 1),
            "remaining": max(0, round(MARKET_SECONDS - elapsed, 1)),
            "up": round(up_mid, 4),
            "down": round(dn_mid, 4),
            "edge": round(abs(up_mid - 0.5), 4),
            "up_shares": up_sh,
            "down_shares": dn_sh,
            "cost": round(cost, 4),
            "mark_value": round(mtm, 4),
            "unrealized": round(mtm - cost, 4),
            "hedge_units": hedge_units,
            "floor_cost": floor_cost,
            "locks": int(_num(match.group("locks"))),
            "grid": int(_num(match.group("grid"))),
            "stopped": stopped,
            "phase": _phase(events, slug, stopped),
        }
        for item in _pending_orders(slug):
            mid = up_mid if item["side"] == "Up" else dn_mid
            item["gap"] = round(mid - item["price"], 4)
            pending.append(item)
        pending.sort(key=lambda item: item["gap"])

    recent = []
    for event in reversed(events[-60:]):
        recent.append({
            "time": _clock(event.get("ts")),
            "label": EVENT_LABEL.get(event.get("event"), event.get("event")),
            "event": event.get("event"),
            "side": event.get("side") or "",
            "price": event.get("price"),
            "shares": event.get("shares"),
            "reason": event.get("reason") or "",
            "cost": event.get("cost"),
            "pnl": event.get("pnl"),
        })

    log_age = None
    if log_path.exists():
        log_age = round(max(0.0, time.time() - log_path.stat().st_mtime), 1)

    return {
        "now": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "log_age": log_age,
        "market": market,
        "locks": pending,
        "session": {
            "settled": len(settles),
            "pnl": round(settled_pnl, 4),
            "today_pnl": round(today_pnl, 4),
            "today_taker_cost": round(today_taker_cost, 4),
            "today_maker_cost": round(today_maker_cost, 4),
            "streak_res": streak_res,
            "streak": streak_count,
            "mart_mult": _mart_mult(streak_res, streak_count),
            "wins": wins,
            "win_rate": round(wins / len(settles), 3) if settles else None,
            "avg": round(settled_pnl / len(settles), 4) if settles else None,
        },
        "rule_streaks": rule_streaks,
        "global_skip_hours": GLOBAL_SKIP_HOURS,
        "recent_results": _recent_market_results(40),
        "reverse_block": _reverse_block_status(),
        "settles": settle_rows[:300],
        "events": recent,
    }


def market_events(slug):
    """单个市场的完整动作流水（按时间正序），供已结算市场浮窗使用。"""
    rows = []
    for event in _events():
        if event.get("slug") != slug:
            continue
        reason = event.get("reason") or ""
        if event.get("cancel_reason"):
            reason = f"{reason} · {event['cancel_reason']}"
        elif event.get("event") == "settle":
            if event.get("force_close"):
                reason = "强平 · 盈利落袋"
            else:
                reason = f"winner={event.get('winner')}"
        rows.append({
            "ts": _num(event.get("ts")),
            "time": _clock(event.get("ts")),
            "elapsed": event.get("elapsed_s"),
            "label": EVENT_LABEL.get(event.get("event"), event.get("event")),
            "event": event.get("event"),
            "side": event.get("side") or "",
            "price": event.get("price"),
            "shares": event.get("shares"),
            "reason": reason,
            "cost": event.get("cost"),
            "pnl": event.get("pnl"),
        })
    rows.sort(key=lambda row: row["ts"])
    return {"slug": slug, "events": rows}


def resolve_slug(query):
    """按完整 slug 或结尾数字查找最近一次出现的市场。"""
    query = query.strip()
    if not query:
        return ""
    suffix = "-" + query if query.isdigit() else query
    found = ""
    for event in _events():
        slug = str(event.get("slug") or "")
        if slug == query or slug.endswith(suffix):
            found = slug
    return found


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, content_type, status=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path in ("/", "/index.html"):
            self._send(HTML_PATH.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            state = dict(_tcache("state", 10.0, build_state))
            # 反向拦截开关实时覆盖：手动切换后若走 10s 状态缓存，按钮会被刷回旧值（跳动）
            state["reverse_block"] = _reverse_block_status()
            self._send(json.dumps(state, ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/mode":
            self._send(json.dumps(_read_engine_status(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/risk":
            self._send(json.dumps(_read_risk(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/series":
            params = parse_qs(parts.query)
            slug_q = (params.get("slug") or [""])[0].strip()
            target = slug_q or None
            # 当前场（无 slug）实时性要求高，缓存 1s；历史场数据不变，缓存 60s
            key = "series:" + slug_q
            ttl = 60.0 if slug_q else 1.0
            self._send(json.dumps(_tcache(key, ttl, lambda: build_series(target)),
                                  ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/btc_feed":
            self._send(json.dumps(_btc_status(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/reverse_block":
            self._send(json.dumps(_reverse_block_status(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/platform":
            # 平台维护状态（status.polymarket.com，缓存 30s）
            self._send(json.dumps(_pm_status(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/outcomes":
            # 维护期间只核验已收盘市场的 outcome（Gamma），不读本地行情
            params = parse_qs(parts.query)
            try:
                limit = max(1, min(40, int(params.get("limit", ["10"])[0])))
            except ValueError:
                limit = 10
            self._send(json.dumps({"rows": _outcomes(limit)}, ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/predict":
            self._send(json.dumps(_predict_snapshot(), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/fair_report":
            params = parse_qs(parts.query)
            try:
                days = float(params.get("days", ["1"])[0])
            except ValueError:
                days = 1.0
            self._send(json.dumps(_fair_report(days), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/params":
            values, updated = runtime_params.read()
            mode = str(_read_engine_status().get("mode") or "")
            dryx = {k: getattr(config, k, None) for k in DRYX_PARAM_KEYS}
            self._send(json.dumps(
                {"values": values, "updated": updated,
                 "bounds": runtime_params.BOUNDS,
                 "mode": mode, "dryx": dryx},
                ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/api/market":
            params = parse_qs(parts.query)
            slug = (params.get("slug") or [""])[0].strip()
            query = (params.get("q") or [""])[0].strip()
            if not slug and query:
                slug = resolve_slug(query)
            self._send(json.dumps(market_events(slug), ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/manual":
            # 只读回执：引擎每拍检查手动指令后写 manual_ack.json
            try:
                ack = json.loads(MANUAL_ACK.read_text(encoding="utf-8") or "{}")
            except (OSError, json.JSONDecodeError):
                ack = {}
            self._send(json.dumps(ack, ensure_ascii=False),
                       "application/json; charset=utf-8")
        else:
            self.send_error(404)

    def do_POST(self):
        parts = urlsplit(self.path)
        path = parts.path
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, ValueError):
            self._send(json.dumps({"error": "bad json"}),
                       "application/json; charset=utf-8", 400)
            return

        if path == "/api/mode":
            action = (payload.get("action") or "").strip()
            if action == "start":
                mode = (payload.get("mode") or "live").strip().lower()
                ok, msg = _start_engine(mode)
                body = {"ok": ok, "msg": msg, "status": _read_engine_status()}
                self._send(json.dumps(body, ensure_ascii=False),
                           "application/json; charset=utf-8")
            elif action == "stop":
                ok = _kill_engine()
                body = {"ok": ok, "msg": "stopped" if ok else "failed",
                        "status": _read_engine_status()}
                self._send(json.dumps(body, ensure_ascii=False),
                           "application/json; charset=utf-8")
            else:
                self._send(json.dumps({"error": "action 需是 start|stop"}),
                           "application/json; charset=utf-8", 400)
        elif path == "/api/btc_feed":
            enabled = bool(payload.get("enabled"))
            flag = _btc_off_flag()
            try:
                if enabled:
                    if flag.exists():
                        flag.unlink()
                else:
                    flag.parent.mkdir(parents=True, exist_ok=True)
                    flag.write_text("paused\n", encoding="utf-8")
            except OSError as exc:
                self._send(json.dumps({"ok": False, "msg": str(exc)},
                                      ensure_ascii=False),
                           "application/json; charset=utf-8", 500)
                return
            self._send(json.dumps({"ok": True, "status": _btc_status()},
                                  ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/reverse_block":
            enabled = bool(payload.get("enabled"))
            try:
                _reverse_block_set_enabled(enabled)
            except OSError as exc:
                self._send(json.dumps({"ok": False, "msg": str(exc)},
                                      ensure_ascii=False),
                           "application/json; charset=utf-8", 500)
                return
            self._send(json.dumps({"ok": True, "status": _reverse_block_status()},
                                  ensure_ascii=False),
                       "application/json; charset=utf-8")
        elif path == "/api/params":
            values, error = runtime_params.validate(payload)
            if error:
                self._send(json.dumps({"error": error}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            saved = runtime_params.write(values)
            self._send(json.dumps(
                {"values": runtime_params.read()[0], "updated": saved["updated"]},
                ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/api/manual":
            side = (payload.get("side") or "").strip()
            kind = (payload.get("kind") or "").strip()
            req_id = str(payload.get("req_id") or "").strip()
            order_id = str(payload.get("order_id") or "").strip()
            if (side not in ("Up", "Down")
                    or kind not in ("maker", "taker", "cancel", "maker_hedge",
                                    "maker055", "maker005", "maker010", "m_ma")
                    or not req_id
                    or (kind == "cancel" and not order_id)):
                self._send(json.dumps(
                    {"ok": False, "msg": "参数错误：side 需 Up|Down，kind 需 maker|taker|cancel|maker_hedge|maker055|maker005|maker010|m_ma（cancel 需 order_id）"},
                    ensure_ascii=False), "application/json; charset=utf-8", 400)
                return
            cmd = {"req_id": req_id, "side": side, "kind": kind,
                   "ts": round(time.time(), 3)}
            if order_id:
                cmd["order_id"] = order_id
            try:
                tmp = MANUAL_CMD.with_suffix(".tmp")
                tmp.write_text(json.dumps(cmd, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, MANUAL_CMD)
            except OSError as exc:
                self._send(json.dumps({"ok": False, "msg": f"写指令失败：{exc}"},
                                      ensure_ascii=False),
                           "application/json; charset=utf-8", 500)
                return
            self._send(json.dumps({"ok": True, "msg": "指令已提交"},
                                  ensure_ascii=False), "application/json; charset=utf-8")
        else:
            self.send_error(404)

    def do_DELETE(self):
        parts = urlsplit(self.path)
        if parts.path != "/api/settle":
            self.send_error(404)
            return
        slug = (parse_qs(parts.query).get("slug") or [""])[0].strip()
        if not slug:
            self._send(json.dumps({"error": "缺少 slug 参数"}),
                       "application/json; charset=utf-8", 400)
            return
        # 按 slug 定位所属数据包（分档后同一市场只在其中一个文件里）
        paths = [path for path in _slug_files(slug) if path.exists()]
        if not paths:
            self._send(json.dumps({"removed": 0}),
                       "application/json; charset=utf-8")
            return
        removed = 0
        for path in paths:
            kept_lines = []
            hit = 0
            for line in path.read_text(encoding="utf-8",
                                       errors="replace").splitlines():
                if slug in line:
                    hit += 1
                    continue
                kept_lines.append(line)
            if not hit:
                continue
            removed += hit
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(kept_lines) + ("\n" if kept_lines else ""),
                           encoding="utf-8")
            tmp.replace(path)
        self._send(json.dumps({"slug": slug, "removed": removed}),
                   "application/json; charset=utf-8")


if __name__ == "__main__":
    print(f"bazhuAi dashboard on http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
