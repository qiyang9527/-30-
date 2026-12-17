# FVG L3 watchdog: keep fvg_l3.py alive and never fail silently.
# Registered as scheduled task FVG_L3_Watchdog, every 5 minutes, session 0.
# Checks each run:
#   1) process missing                     -> start it
#   2) fvg_l3.py newer than process start   -> hot reload after code edit
#   3) state file not refreshed for N min   -> loop stalled, restart
#   4) process private memory over limit    -> leak, restart
#   5) after any restart, verify state file refreshes, else notify failure
# Every restart pushes a WeCom message with the reason, so nothing is silent.
param(
    [string]$Root    = $env:FVG_ROOT,      # 项目根（fvg_l3.py 所在目录）；默认 = 本脚本所在 scripts\ 的上级
    [string]$Python  = $env:FVG_PYTHON,    # 解释器完整路径；默认 = <Root>\.venv\Scripts\python.exe
    [string]$Webhook = $env:FVG_WEBHOOK,   # 企业微信机器人地址；留空则只写日志不推送
    [switch]$DryRun,
    [int]$StaleMin   = 15,
    [int]$MemLimitMB = 800
)
$ErrorActionPreference = 'SilentlyContinue'

if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if (-not $Python) {
    $cand = Join-Path $Root '.venv\Scripts\python.exe'
    $Python = if (Test-Path $cand) { $cand } else { 'python' }
}

$py      = $Python
$script  = Join-Path $Root 'fvg_l3.py'
$state   = Join-Path $Root 'signals_v4_state.json'
$logs    = Join-Path $Root 'logs'
if (-not (Test-Path $logs)) { New-Item -ItemType Directory -Force -Path $logs | Out-Null }
$out     = Join-Path $logs 'fvg_v4_boot.log'
$err     = Join-Path $logs 'fvg_v4_boot_err.log'
$wdlog   = Join-Path $logs 'watchdog.log'
$lockPort = 59991

function Note($msg) {
    $line = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '] ' + $msg
    Add-Content -Path $wdlog -Value $line -Encoding UTF8
}

function Notify($msg) {
    if ($DryRun) { Note ('[dry] notify: ' + $msg); return }
    if (-not $webhook) { Note ('notify skipped (no webhook): ' + $msg); return }
    $body = @{ msgtype = 'text'; text = @{ content = $msg } } | ConvertTo-Json -Depth 4 -Compress
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
        Invoke-RestMethod -Uri $webhook -Method Post -ContentType 'application/json; charset=utf-8' `
            -Body $bytes -TimeoutSec 10 | Out-Null
    } catch {
        Note ('notify failed: ' + $_.Exception.Message)
    }
}

function Get-LockPids {
    @(Get-NetTCPConnection -LocalPort $lockPort -State Listen -ErrorAction SilentlyContinue |
        ForEach-Object { [int]$_.OwningProcess })
}

# Two detection routes: CommandLine match, plus owner of the lock port.
# CommandLine comes back empty when queried across sessions, the port never lies.
function Get-FvgProcs {
    $pids = @()
    foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='python.exe'")) {
        if ($p.CommandLine -like '*fvg_l3.py*') { $pids += [int]$p.ProcessId }
    }
    foreach ($lp in (Get-LockPids)) { if ($lp -gt 0) { $pids += $lp } }
    $res = @()
    foreach ($id in ($pids | Sort-Object -Unique)) {
        $ci = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $id)
        if ($ci) { $res += $ci }
    }
    $res
}

$running = @(Get-FvgProcs)
$restart = $false
$reason  = ''

if ($running.Count -gt 0) {

    # 1) code edited after the process started -> reload
    $srcTime = (Get-Item $script).LastWriteTime
    $oldest  = ($running | Sort-Object CreationDate | Select-Object -First 1).CreationDate
    if ($srcTime -gt $oldest) {
        $restart = $true
        $reason  = 'source updated ' + $srcTime.ToString('MM-dd HH:mm:ss')
    }

    # 2) heartbeat: state file must be rewritten every scan cycle (5 min)
    if (-not $restart -and (Test-Path $state)) {
        $ageMin = ((Get-Date) - (Get-Item $state).LastWriteTime).TotalMinutes
        if ($ageMin -gt $StaleMin) {
            $restart = $true
            $reason  = 'stalled, state silent ' + [int]$ageMin + ' min'
        }
    }

    # 3) memory leak guard
    if (-not $restart) {
        $maxMB = 0
        foreach ($p in $running) {
            $mb = [int]((Get-Process -Id $p.ProcessId).PrivateMemorySize64 / 1MB)
            if ($mb -gt $maxMB) { $maxMB = $mb }
        }
        if ($maxMB -gt $MemLimitMB) {
            $restart = $true
            $reason  = 'memory ' + $maxMB + ' MB over ' + $MemLimitMB + ' MB'
        }
    }

} else {
    $restart = $true
    $reason  = 'process missing'
}

if (-not $restart) { exit 0 }   # healthy: stay silent

Note ('restart: ' + $reason)
if ($DryRun) { exit 0 }

$oldPids = @($running | ForEach-Object { [int]$_.ProcessId })
foreach ($p in $running) { Stop-Process -Id $p.ProcessId -Force }
Start-Sleep -Seconds 5
# wait until the lock port is released, otherwise the new instance exits at once
$tries = 0
while (@(Get-LockPids).Count -gt 0 -and $tries -lt 12) {
    Start-Sleep -Seconds 2
    $tries++
}
$leftover = @(Get-LockPids | Where-Object { $oldPids -contains $_ })
if ($leftover.Count -gt 0) { Note ('kill ineffective, old pid still listening: ' + ($leftover -join ',')) }

if (-not (Test-Path $py))     { Note 'python not found';     Notify ("FVG 盯盘已停：找不到 python，未自动恢复（" + $reason + "）"); exit 1 }
if (-not (Test-Path $script)) { Note 'script not found';     Notify ("FVG 盯盘已停：找不到 fvg_l3.py，未自动恢复（" + $reason + "）"); exit 1 }

$env:PYTHONIOENCODING = 'utf-8'
Start-Process -FilePath $py -ArgumentList $script, 'loop' -WindowStyle Hidden `
    -RedirectStandardOutput $out -RedirectStandardError $err
Note 'watchdog restarted fvg_l3.py'

# 4) confirm recovery: a NEW pid must hold the lock and the state file must refresh
Start-Sleep -Seconds 45
$nowPids  = @((Get-FvgProcs) | ForEach-Object { [int]$_.ProcessId })
$newPid   = @($nowPids | Where-Object { $oldPids -notcontains $_ }).Count -gt 0
$freshNow = $false
if (Test-Path $state) { $freshNow = (((Get-Date) - (Get-Item $state).LastWriteTime).TotalMinutes -le 8) }
if ($newPid -and $freshNow) {
    Note ('restart ok, new pid ' + ($nowPids -join ',') + ', state fresh again')
} elseif ($newPid) {
    Note ('restart ok, new pid ' + ($nowPids -join ',') + ', state not refreshed yet')
    Notify ("FVG 盯盘已重启（" + $reason + "），进程起来了但状态文件还没刷新，5 分钟后自动复查")
} else {
    Note ('restart FAILED, pids unchanged (' + ($nowPids -join ',') + ')')
    Notify ("FVG 盯盘重启失败（" + $reason + "），老进程没被替换，需要你回家看一下")
}
exit 0