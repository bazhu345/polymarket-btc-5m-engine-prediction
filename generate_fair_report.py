# -*- coding: utf-8 -*-
"""每日公允定价报告生成器（供 Windows 计划任务调用）。

运行 fair_dashboard.py --days 1，将完整报告写入 data/fair_report_YYYYMMDD.txt。
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    out = ROOT / "data" / ("fair_report_%s.txt" % time.strftime("%Y%m%d"))
    r = subprocess.run(
        [sys.executable, str(ROOT / "fair_dashboard.py"), "--days", "1"],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)
    text = r.stdout or ""
    if r.stderr:
        text += "\n" + r.stderr
    header = "# 公允定价每日报告 生成于 %s\n\n" % time.strftime("%Y-%m-%d %H:%M:%S")
    out.write_text(header + text, encoding="utf-8")
    print("written:", out, "bytes=", out.stat().st_size)


if __name__ == "__main__":
    main()
