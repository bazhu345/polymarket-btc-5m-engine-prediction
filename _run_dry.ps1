$env:ENTRY_EDGE_ONLY = "1"
$env:FIXED_LOCKS = "0.18,0.09"
$env:GRID_PCT = "0.30"
$env:THETA = "0.80"
$env:REVERSAL_PCT = "0.03"
$env:MAX_ENTRY_ELAPSED = "60"
$env:STOP_DELAY_CLOSE = "1"
$env:PYTHONIOENCODING = "utf-8"
Set-Location "E:\bazhuAi\bazhuAi"
$log = "E:\bazhuAi\bazhuAi\run_dry_v04.log"
# tee 模式：stdout 同时追加到日志文件（不阻塞管道）
& "E:\trae\python312\python.exe" -u run.py 2>&1 | Tee-Object -FilePath $log -Append
