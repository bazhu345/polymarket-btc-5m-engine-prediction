param([string]$SelfTask = 'bazhuai_switch_paper_1930')
# One-shot task: DryX live -> paper. Archive+reset risk ledger, then start paper.
$ErrorActionPreference = 'Continue'
$root = 'E:\bazhuAi\bazhuAi'
$logFile = Join-Path $root 'data\switch_log.txt'

function Log($msg) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" |
        Out-File -FilePath $logFile -Append -Encoding utf8
}

Log 'auto-switch start: live -> dryx paper'

# 1. Stop and disable live.
Stop-ScheduledTask -TaskName 'bazhuai_live' -ErrorAction SilentlyContinue
Start-Sleep -Seconds 3
$pidFile = Join-Path $root 'data\engine.pid'
if (Test-Path -LiteralPath $pidFile) {
    try {
        $info = Get-Content -LiteralPath $pidFile -Raw | ConvertFrom-Json
        if ($info.mode -eq 'live' -and $info.pid) {
            Stop-Process -Id ([int]$info.pid) -Force -ErrorAction SilentlyContinue
            Log ('stale live engine stopped, pid=' + $info.pid)
        }
    } catch {
        Log 'pidfile parse failed'
    }
}
Start-Sleep -Seconds 1
Disable-ScheduledTask -TaskName 'bazhuai_live' -ErrorAction SilentlyContinue | Out-Null
Log 'live stopped and disabled'

# 2. Archive the live ledger and reset, so paper starts from 0 / 50.
$risk = Join-Path $root 'data\dryx_risk.json'
if (Test-Path -LiteralPath $risk) {
    $stamp = Get-Date -Format 'yyyyMMdd_HHmm'
    $archive = Join-Path $root ("data\dryx_risk.live_{0}.json" -f $stamp)
    Copy-Item -LiteralPath $risk -Destination $archive -Force
    $epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $fresh = [ordered]@{
        date         = (Get-Date -Format 'yyyy-MM-dd')
        target_usd   = 1.0
        limit_usd    = 50.0
        today_cost   = 0.0
        today_pnl    = 0.0
        trades       = 0
        tripped      = $false
        tripped_at   = $null
        last_updated = $epoch
    } | ConvertTo-Json
    [System.IO.File]::WriteAllText($risk, $fresh,
        (New-Object System.Text.UTF8Encoding($false)))
    Log ('risk archived as ' + (Split-Path $archive -Leaf) + ' and reset to 0')
} else {
    Log 'risk file missing, skip archive'
}

# 3. Start paper.
Enable-ScheduledTask -TaskName 'bazhuai_dryx_paper' -ErrorAction SilentlyContinue | Out-Null
Start-ScheduledTask -TaskName 'bazhuai_dryx_paper'
Start-Sleep -Seconds 8
$paperState = (Get-ScheduledTask -TaskName 'bazhuai_dryx_paper' -ErrorAction SilentlyContinue).State
Log ('paper task state=' + $paperState)

# 4. Self delete.
if ($SelfTask) {
    Unregister-ScheduledTask -TaskName $SelfTask -Confirm:$false -ErrorAction SilentlyContinue
}
Log 'auto-switch done'
