# -*- coding: utf-8 -*-
"""看板看门狗：每分钟检查 127.0.0.1:8766，不通则重启看板计划任务。

由计划任务 bazhuai_watchdog 每分钟触发；健康时不写日志。
pythonw 无控制台，所有异常都必须写进 watchdog.log，否则会静默退出。
"""
import socket
import subprocess
import time
import traceback
import urllib.request
from pathlib import Path

PORT = 8766
TASK = "bazhuai_dashboard"
LOG = Path(r"E:\bazhuAi\bazhuAi\watchdog.log")


def log(msg):
    try:
        if LOG.exists() and LOG.stat().st_size > 1024 * 1024:
            LOG.write_text("", encoding="utf-8")
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def healthy():
    """端口可连 + /api/state 返回 200 视为健康。"""
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=2):
            pass
    except OSError:
        return False
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/api/state", timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main():
    if healthy():
        return
    log("[watchdog] 8766 不可用，重启看板任务")
    try:
        out = run(["schtasks", "/run", "/tn", TASK])
        log(f"[watchdog] schtasks 返回码 {out.returncode}")
    except Exception as exc:
        log(f"[watchdog] schtasks 调用失败：{exc!r}")
    for i in range(60):
        time.sleep(1)
        if healthy():
            log(f"[watchdog] 看板已恢复（{i + 1}s）")
            return
    log("[watchdog] 60s 内未恢复，仍不可用")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[watchdog] 未捕获异常：\n" + traceback.format_exc())
