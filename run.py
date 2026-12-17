"""bazhuAi 入口：dryx / live 模式通用循环。

运行：
    # DryX 纸面模式（默认，不真实下单）
    python -u run.py --mode dryx

    # DryX Live 真实交易（需配置 API key 与三重确认）
    python -u run.py --mode live

PID file：data/engine.pid 存 {"pid": int, "mode": "dryx"|"live", "started_at": unix_ts}。
旧 DRY 干跑入口位于 E:\\bazhuAi\\dry，与本目录互不影响。
"""
import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# 控制台/重定向输出统一 UTF-8，避免 emoji 日志在 GBK 下抛 UnicodeEncodeError 把引擎打死
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
logging.raiseExceptions = False

import config
import pmclient
from engine import DryXEngine
from feed import MarketFeed

# ---------- PID file 互斥 ----------
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
PID_FILE = DATA_DIR / "engine.pid"


def _pid_alive(pid):
    """检查 Windows 进程是否存活。"""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x100000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    exit_code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
    kernel32.CloseHandle(handle)
    return exit_code.value == 259  # STILL_ACTIVE


def _kill_pid(pid):
    """尽量杀掉目标 PID（跨平台）。"""
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
            os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _claim_slot(mode):
    """启动前占坑：杀异 mode 残留 → 同 mode 在跑则拒绝 → 写 pid file。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # 1. 检查同 mode 是否在跑
    if PID_FILE.exists():
        try:
            info = json.loads(PID_FILE.read_text())
            other_pid = int(info.get("pid", 0))
            other_mode = info.get("mode", "")
            if other_pid > 0 and _pid_alive(other_pid):
                if other_mode == mode:
                    raise SystemExit(f"bazhuAi {mode} 已在运行 (pid={other_pid})，拒绝重复启动")
                # 异 mode → 杀掉它，让出坑位
                print(f"[run] 检测到 {other_mode} 模式残留 (pid={other_pid})，正在杀...")
                _kill_pid(other_pid)
                time.sleep(1.0)
            # 残留文件但进程死了 → 直接覆盖
        except (json.JSONDecodeError, ValueError):
            pass

    # 2. 写 pid file
    PID_FILE.write_text(json.dumps({
        "pid": os.getpid(),
        "mode": mode,
        "started_at": int(time.time()),
    }))
    print(f"[run] pidfile 已写入: {PID_FILE}  (pid={os.getpid()}, mode={mode})")


def _release_slot():
    """退出时清 pid file（仅当 pid 匹配时，避免误伤新启动的实例）。"""
    try:
        if PID_FILE.exists():
            info = json.loads(PID_FILE.read_text())
            if int(info.get("pid", 0)) == os.getpid():
                PID_FILE.unlink(missing_ok=True)
                print("[run] pidfile 已清理")
    except Exception:
        pass


# ---------- 日志 ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("bazhuai")


def _setup_file_log(mode):
    """FileHandler 写 mode 专用日志，与 Dashboard 无锁冲突。"""
    try:
        fname = {"dryx": "run_dryx_engine.log", "live": "run_live_engine.log"}[mode]
        _fh = logging.FileHandler(ROOT / fname, mode="a", encoding="utf-8")
        _fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(_fh)
    except Exception:
        pass


async def main(mode):
    _setup_file_log(mode)

    if mode == "dryx":
        # DryX 纸面模式：与实盘共用执行器接口，模拟 taker/maker/撤单与结算
        config.DRY_RUN = True
        config.LOG_PATH = DATA_DIR / "bazhuai_dryx.jsonl"
        log.info("bazhuAi DRYX PAPER start · 完整纸面撮合(taker+maker) · tick=%.2fs · 锚点后%.0fs ask>=%.2f → %.0f份",
                 config.TICK_SECONDS, config.DRYX_MIN_SECONDS,
                 config.DRYX_ASK_MIN, config.DRYX_SHARES)
    elif mode == "live":
        # DryX Live — 真实下单，三重确认缺一不可
        confirm = os.getenv("BAZHU_LIVE_CONFIRM") == "1"
        live_env = os.getenv("POLYMARKET_ENABLE_LIVE") == "1"
        ready, why = pmclient.live_ready()
        if not (confirm and live_env and ready):
            raise SystemExit(
                "实盘三重确认未通过，拒绝启动：\n"
                f"  BAZHU_LIVE_CONFIRM={'1' if confirm else '未设置'}\n"
                f"  POLYMARKET_ENABLE_LIVE={'1' if live_env else '未设置'}\n"
                f"  环境：{why}")
        config.DRY_RUN = False
        config.LOG_PATH = DATA_DIR / "bazhuai_live.jsonl"
        from live_exec import LiveExec
        executor = LiveExec()
        bal = executor.balance()
        if bal <= 0:
            raise SystemExit(f"USDC 余额不可用（{bal:.2f}），拒绝启动实盘")
        # 恢复实盘：清掉上次「余额不足」留下的 TEST 标志
        try:
            (DATA_DIR / "test_mode.flag").unlink()
        except OSError:
            pass
        log.warning("=" * 60)
        log.warning("bazhuAi DryX LIVE · 真实下单 · tick=%.2fs balance=$%.2f",
                    config.TICK_SECONDS, bal)
        log.warning("策略：末次交叉领先方 / 无交叉持续领先 · 锚点后%.0fs ask>=%.2f → %.0f份 · 一局一次",
                    config.DRYX_MIN_SECONDS, config.DRYX_ASK_MIN, config.DRYX_SHARES)
        log.warning("=" * 60)
        engine = DryXEngine(executor=executor)
    else:
        raise SystemExit(f"未知 mode: {mode}")

    if mode == "dryx":
        from live_exec import PaperExec
        engine = DryXEngine(executor=PaperExec())

    feed = MarketFeed()
    await feed.start()
    last_discover = time.monotonic()
    last_stale_refresh = 0.0
    try:
        while True:
            interval = config.REDISCOVER_SECONDS if feed.market else 2.0
            # 临近收盘加速发现：旧市场最后 N 秒改用 1s 轮询，
            # 让新市场开盘后 1s 内被接入（否则最多会有 REDISCOVER_SECONDS 秒的空白期）
            if feed.market:
                remain = float(feed.market.get("end_ts") or 0) - time.time()
                if remain <= config.REDISCOVER_FAST_SECONDS:
                    interval = min(interval, 1.0)
            if time.monotonic() - last_discover >= interval:
                await feed.refresh_market()
                await feed.refresh_stale()
                last_discover = time.monotonic()
            # WS 断线/盘口陈旧兜底：任何 token 超过 STALE_SECONDS 未更新就立即 REST 补拉（限频 0.8s）
            if feed.stale_tokens() and time.monotonic() - last_stale_refresh >= 0.8:
                await feed.refresh_stale()
                last_stale_refresh = time.monotonic()
            engine.on_tick(feed)
            await asyncio.sleep(config.TICK_SECONDS)
    finally:
        await feed.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["dryx", "live"],
                        default=os.getenv("BAZHU_MODE", "dryx"))
    args = parser.parse_args()
    _claim_slot(args.mode)
    try:
        asyncio.run(main(args.mode))
    except KeyboardInterrupt:
        pass
    except BaseException:
        log.exception("engine fatal · mode=%s", args.mode)
        raise
    finally:
        _release_slot()
