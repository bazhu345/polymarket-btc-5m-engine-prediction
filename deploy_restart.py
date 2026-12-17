# -*- coding: utf-8 -*-
"""部署重启工具 v2：默认在「结算后窗口」重启引擎/看板，零孤儿持仓风险。

窗口策略（默认 post-settle）：
  旧引擎在市场结束（boundary）后的第一个 tick 结算：写 settle 事件并 record_pnl。
  结算后它对新市场最初几秒不可能有持仓/挂单（入场需要 edge/spread/盘口历史，
  各策略触发均依赖运行时长），因此「settle 一落盘就杀旧进程」= 零孤儿风险。
  代价：新引擎初始化约 78s，重启时所在市场只能 warmup 观察，下一场 t=0 接入。

  执行流程：等到 boundary 后轮询 jsonl 的 settle 事件（每 0.4s）——
  见到 settle 立即杀；到 --delay（默认 4s）未见则继续等到 --settle-cap（默认 15s）；
  仍未见则强制杀并打印提示（该场可能无持仓，本就无账可丢），建议人工核对 today_pnl。

进程查杀：不再依赖 engine.pid（13:23 那次 kill 未生效的教训），
  按 Win32_Process 命令行精确匹配（引擎含 run.py、看板含 dashboard.py），
  taskkill /F /T 连子进程一起杀，再轮询 WMI 确认真死（≤10s，失败二轮强杀）。

旧模式 --lead N（兼容保留）：开盘前 N 秒启动，让新引擎在开盘时就绪。
  注意：这会在旧市场进行中强杀（正是 13:23 丢 4.92 结算的原因），仅作应急。

用法（在项目根目录执行）：
    python deploy_restart.py                      # 默认：结算后窗口重启
    python deploy_restart.py --delay 4            # 自定义结算后可杀延迟秒数
    python deploy_restart.py --settle-cap 15      # 自定义等 settle 的上限秒数
    python deploy_restart.py --lead 90            # 旧模式：开盘前 90s 启动
    python deploy_restart.py --credit-pnl 4.92    # 杀后空窗给 today_pnl 加回 X（账目修正）
    python deploy_restart.py --dry-run            # 只打印计划，不执行
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import config

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent
TASKS = ("bazhuai_live", "bazhuai_dashboard")
CYCLE = 300.0       # 市场周期（秒）
KILL_MARKERS = (("引擎", "run.py"), ("看板", "dashboard.py"))


def _fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def run_ps(script, timeout=90):
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-Command", script]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ---------- 计划 ----------

def plan_lead(lead, now):
    """旧模式：开盘前 lead 秒启动。返回 (boundary, target, 说明)。"""
    boundary = (now // CYCLE + 1) * CYCLE
    target = boundary - lead
    while target <= now + 1:                     # 已错过提前量 → 再等一场
        boundary += CYCLE
        target = boundary - lead
    return boundary, target, ("开盘前 %.0fs 启动（开盘 %s）"
                              "⚠ 会在旧市场进行中强杀，结算可能丢失" % (lead, _fmt(boundary)))


def plan_post_settle(delay, cap, now):
    """默认模式：结算后窗口。返回 (boundary, 说明)。"""
    b0 = (now // CYCLE) * CYCLE                  # 刚结束那场的结算点
    if 0 <= now - b0 <= delay + 2:               # 刚过结算点 → 直接进入确认/查杀流程
        return b0, "刚过结算点 %s（+%.0fs）→ 立即执行" % (_fmt(b0), now - b0)
    boundary = b0 + CYCLE
    return boundary, ("结算后窗口：市场 %s 结算，settle 确认后重启（最迟 %s）"
                      % (_fmt(boundary), _fmt(boundary + max(cap, delay))))


# ---------- settle 事件轮询 ----------

def _bj_bucket(ts):
    """与 engine._bj_bucket 一致：北京时间 8 小时一档，如 20261130_08。"""
    t = time.gmtime(ts + 8 * 3600)
    hours = max(1, int(getattr(config, "JSONL_ROTATE_HOURS", 8)))
    return "%04d%02d%02d_%02d" % (t.tm_year, t.tm_mon, t.tm_mday,
                                  (t.tm_hour // hours) * hours)


def _tail_lines(path, nbytes=65536):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            return f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return []


def find_settle(boundary):
    """在旧市场所属 jsonl 尾部找本次结算的 settle 事件；返回事件 dict 或 None。

    settle 事件先落盘、record_pnl 紧随其后 → 见到事件即代表账已入。
    """
    start = int(boundary - CYCLE)
    data_dir = Path(config.DATA_DIR)
    candidates = []
    primary = config.LOG_PATH.with_name("%s_%s%s" % (
        config.LOG_PATH.stem, _bj_bucket(start), config.LOG_PATH.suffix))
    if primary.exists():
        candidates.append(primary)
    try:
        newest = sorted(data_dir.glob("bazhuai_live_*.jsonl"),
                        key=lambda p: p.stat().st_mtime, reverse=True)[:2]
    except OSError:
        newest = []
    for p in newest:
        if p not in candidates:
            candidates.append(p)
    for path in candidates:
        for line in reversed(_tail_lines(path)):
            if '"settle"' not in line:
                continue
            try:
                d = json.loads(line.strip())
            except Exception:
                continue
            if (d.get("event") == "settle"
                    and str(d.get("slug", "")).endswith(str(start))
                    and (d.get("ts") or 0) >= boundary - 15):
                return d
    return None


def wait_for_settle(boundary, delay, cap):
    """boundary 后轮询 settle 事件：见到即返回（调用方立刻杀）。
    到 delay 未见 → 继续等到 cap；到 cap 仍未见到 → 返回 None（强制杀）。"""
    hard = boundary + max(cap, delay)
    warned = False
    while True:
        now = time.time()
        if now >= hard:
            print("[warn] +%.1fs 未见 settle（该场可能无持仓或盘口停滞）→ 强制继续" % (now - boundary))
            return None
        ev = find_settle(boundary)
        if ev:
            print("[settle] +%.1fs 确认结算 pnl=%+.2f winner=%s%s"
                  % (now - boundary, float(ev.get("pnl") or 0.0), ev.get("winner"),
                     "（forced）" if ev.get("forced") else ""))
            return ev
        if not warned and now >= boundary + delay:
            print("[settle] +%.0fs 未见 settle，继续等待至 +%.0fs ..." % (delay, cap))
            warned = True
        time.sleep(0.4)


# ---------- 进程查杀 ----------

def find_pids(marker):
    """按命令行精确匹配 python 进程（引擎含 run.py，看板含 dashboard.py）。
    排除本工具自身（防自匹配误杀）。"""
    script = ("Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%%'\" | "
              "Where-Object { $_.CommandLine -like '*bazhuAi*' "
              "-and $_.CommandLine -like '*%s*' "
              "-and $_.CommandLine -notlike '*deploy_restart.py*' "
              "-and $_.ProcessId -ne %d } | "
              "Select-Object -ExpandProperty ProcessId"
              % (marker, os.getpid()))
    out = run_ps(script, timeout=30)
    pids = []
    for tok in (out.stdout or "").split():
        try:
            pids.append(int(tok))
        except ValueError:
            pass
    return pids


def taskkill(pids):
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, text=True, timeout=20)
        except Exception:
            pass


def wait_gone(marker, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not find_pids(marker):
            return True
        time.sleep(0.5)
    return not find_pids(marker)


def hard_stop():
    """停计划任务 → 按命令行杀进程 → 轮询确认真死。返回报告文本。"""
    run_ps("Stop-ScheduledTask -TaskName %s" % ",".join(TASKS))
    msgs = []
    for label, marker in KILL_MARKERS:
        pids = find_pids(marker)
        if not pids:
            msgs.append("%s：无残留进程" % label)
            continue
        taskkill(pids)
        if wait_gone(marker):
            msgs.append("%s：已杀 %s 并确认退出" % (label, pids))
        else:
            taskkill(find_pids(marker))          # 第二轮强杀
            if wait_gone(marker, 5):
                msgs.append("%s：第二轮杀掉并确认退出" % label)
            else:
                msgs.append("%s：⚠ 强杀后仍存活 %s" % (label, find_pids(marker)))
    return "；".join(msgs)


# ---------- 账目修正 ----------

def credit_pnl(amount):
    """kill 后空窗把 X 加回 today_pnl。

    引擎只在下单/结算时写 dryx_risk.json，旧进程已死、新进程未起，此窗口独占安全。
    """
    p = Path(config.DATA_DIR) / "dryx_risk.json"
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        return "⚠ 读取失败，跳过：%s" % e
    if data.get("date") != today:
        return "⚠ 日期 %s ≠ 今天 %s，跳过（跨日自动清零）" % (data.get("date"), today)
    old = float(data.get("today_pnl", 0.0))
    data["today_pnl"] = round(old + amount, 6)
    data["last_updated"] = int(time.time())
    tmp = p.with_name(p.stem + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return "today_pnl %+.4f → %+.4f（加回 %+.2f）" % (old, data["today_pnl"], amount)


# ---------- 任务启停 ----------

def task_state(name):
    out = run_ps("(Get-ScheduledTask -TaskName %s).State" % name, timeout=20)
    return (out.stdout or "").strip()


def wait_task(name, targets, timeout):
    """轮询任务状态，直到进入 targets 之一或超时；返回最后看到的状态。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = task_state(name)
        if state in targets:
            return state
        time.sleep(1)
    return task_state(name)


def wait_port(port, timeout=15.0):
    """轮询本机端口出现 LISTENING（确认看板真正起来，Start 被忽略/秒退时兜底）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            out = subprocess.run(["netstat", "-ano"], capture_output=True,
                                 text=True, timeout=30).stdout or ""
        except Exception:
            out = ""
        if any((":%d " % port) in ln and "LISTENING" in ln
               for ln in out.splitlines()):
            return True
        time.sleep(1.0)
    return False


def start_tasks():
    """启动两个任务并逐个等 Running（引擎起不来时重试一次）。"""
    for name in TASKS:                       # 等旧实例状态归 Ready，避免 Start 被忽略
        wait_task(name, ("Ready", "Disabled"), 10)
    run_ps("Start-ScheduledTask -TaskName %s" % ",".join(TASKS))
    states = {name: wait_task(name, ("Running",), 25) for name in TASKS}
    if states.get("bazhuai_live") != "Running":
        run_ps("Start-ScheduledTask -TaskName bazhuai_live")
        states["bazhuai_live"] = wait_task("bazhuai_live", ("Running",), 25)
    # 看板两次部署后均出现"状态 Ready 且端口未监听"的假启动 → 端口校验 + 重试
    if not wait_port(8766):
        print("[warn] 看板端口 8766 未监听，重试启动 ...")
        run_ps("Stop-ScheduledTask -TaskName bazhuai_dashboard")
        time.sleep(2)
        run_ps("Start-ScheduledTask -TaskName bazhuai_dashboard")
        wait_port(8766, 20)
    out = run_ps("Get-ScheduledTask -TaskName %s | "
                 "Select-Object TaskName,State | Format-Table -AutoSize | Out-String"
                 % ",".join(TASKS))
    return (out.stdout or ""), states


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lead", type=float, default=None,
                    help="旧模式：开盘前 N 秒启动（不指定则用默认结算后窗口）")
    ap.add_argument("--delay", type=float, default=4.0,
                    help="结算后多少秒起可杀（默认 4；settle 提前出现则更早杀）")
    ap.add_argument("--settle-cap", type=float, default=15.0,
                    help="等 settle 事件的上限秒数（默认 15，超时强制杀）")
    ap.add_argument("--credit-pnl", type=float, default=None,
                    help="杀掉旧引擎后给 today_pnl 加回的金额（账目修正，如 4.92）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不执行")
    args = ap.parse_args()

    now = time.time()
    if args.lead is not None:
        boundary, target, why = plan_lead(args.lead, now)
        print("[plan] %s · 执行时刻 %s · 等待 %.0fs"
              % (why, _fmt(target), max(0.0, target - now)))
        if args.dry_run:
            print("[dry-run] 未执行")
            return 0
        if target > now:
            print("[wait] 倒计时开始（Ctrl+C 可取消）")
            time.sleep(target - now)
    else:
        boundary, why = plan_post_settle(args.delay, args.settle_cap, now)
        print("[plan] %s" % why)
        if args.dry_run:
            print("[dry-run] 未执行")
            return 0
        if boundary > now:
            print("[wait] 倒计时开始（Ctrl+C 可取消）")
            time.sleep(boundary - now)
        wait_for_settle(boundary, args.delay, args.settle_cap)

    print("[exec] %s 停止并查杀旧进程 ..." % _fmt(time.time()))
    print("[kill] %s" % hard_stop())
    if args.credit_pnl is not None:
        print("[credit] %s" % credit_pnl(args.credit_pnl))
    table, states = start_tasks()
    print(table.strip())
    print("[exec] 任务状态：%s" % json.dumps(states, ensure_ascii=False))
    print("[done] 重启完成，请检查 run_live_console.log 是否有 DryX init / Traceback，"
          "并核对 dryx_risk.json 的 today_pnl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
