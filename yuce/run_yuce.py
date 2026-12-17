# -*- coding: utf-8 -*-
"""预测进程启动器：把 5_live_inference.py 的输出重定向到日志后运行（供计划任务调用）。"""
import os
import runpy
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG = BASE / "run_yuce_console.log"

os.chdir(BASE)
sys.path.insert(0, str(BASE))

log = open(LOG, "a", encoding="utf-8", buffering=1)
sys.stdout = log
sys.stderr = log

print("\n" + "=" * 60)
print("[launcher] start", flush=True)

runpy.run_path(str(BASE / "5_live_inference.py"), run_name="__main__")
