# 注册 FVG 看门狗计划任务（每 5 分钟一轮）
# 用法：
#   powershell -ExecutionPolicy Bypass -File install_watchdog_task.ps1
#   powershell -ExecutionPolicy Bypass -File install_watchdog_task.ps1 -Root D:\Projects\quant -TaskName FVG_L3_Watchdog
#
# 说明：
#   * 默认以当前登录用户的交互身份运行，只在已登录时生效（足够用于 7x24 挂机，电脑不注销即可）。
#   * 若需要「未登录也跑」，自行加 /RU 和 /RP，或改用 Xs4U 方案，但普通用户账户可能会被策略拒绝。
param(
    [string]$Root     = $env:FVG_ROOT,
    [string]$TaskName = 'FVG_L3_Watchdog'
)
$ErrorActionPreference = 'Stop'

if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
$wd = Join-Path $Root 'watchdog_fvg.ps1'
if (-not (Test-Path $wd)) { throw "找不到 $wd，请确认它将与本脚本同目录" }

$tr = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $wd + '"'

schtasks /Create /TN $TaskName /SC MINUTE /MO 5 /F /TR $tr | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'schtasks 创建失败（可能需要管理员或任务已存在且被锁定）' }

Write-Host "已注册计划任务 $TaskName"
Write-Host "  动作：$tr"
Write-Host "  频率：每 5 分钟"
Write-Host ""
Write-Host "立即跑一轮验证：Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "看结果：       Get-Content (Join-Path '$Root' 'logs\watchdog.log') -Tail 20"