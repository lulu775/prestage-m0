# ===========================================================================
# PreStage M0 - 注册 / 移除"登录时自启"的用户级任务计划
#
#   powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Start
#   powershell -ExecutionPolicy Bypass -File .\tools\install_autostart.ps1 -Remove
#
# 特点：
#   - 普通权限（RunLevel Limited），不需要管理员
#   - 只在当前用户登录时触发（采集器要用用户会话的探针和 DPAPI）
#   - 隐藏窗口；日志在 %LOCALAPPDATA%\PreStage\collector.log
#   - 采集器崩溃时由启动器自己重试（最多 3 次，60s 间隔）；
#     Task Scheduler 的 RestartOnFailure 在本机实测不生效，所以不依赖它
#   - 不做执行时间限制
# ===========================================================================
[CmdletBinding()]
param(
    [switch]$Remove,
    [switch]$Start
)

$ErrorActionPreference = 'Stop'
$TaskName = 'PreStage M0'
$Root = Split-Path -Parent $PSScriptRoot
$Vbs = Join-Path $Root 'tools\start_prestage.vbs'
$User = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

if ($Remove) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Host "任务不存在：$TaskName"
        return
    }
    if ($task.State -eq 'Running') {
        Stop-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 1
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已移除任务：$TaskName"
    return
}

if (-not (Test-Path -LiteralPath $Vbs)) {
    throw "找不到启动器：$Vbs"
}

$action = New-ScheduledTaskAction `
    -Execute 'wscript.exe' `
    -Argument ('//nologo "{0}"' -f $Vbs) `
    -WorkingDirectory $Root

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
try {
    # 登录后等 30 秒，避开开机高峰，也让桌面/探针先就绪
    $trigger.Delay = 'PT30S'
} catch {
    Write-Warning "这个系统不支持设置登录延迟，任务仍会注册。"
}

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable

# Interactive：只在用户登录的会话里跑。Limited：绝不提权。
$principal = New-ScheduledTaskPrincipal `
    -UserId $User -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description 'PreStage M0：登录时启动只采集、不打扰的本地采集器（用户级，普通权限）。' `
    -Force | Out-Null

$task = Get-ScheduledTask -TaskName $TaskName
Write-Host "已注册任务：$TaskName（状态 $($task.State)）"
Write-Host "  用户    $User（普通权限，仅登录时运行）"
Write-Host "  启动    wscript.exe //nologo `"$Vbs`""
Write-Host "  日志    $env:LOCALAPPDATA\PreStage\collector.log"
Write-Host "  立即跑  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Start"
Write-Host "  移除    powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Remove"

if ($Start) {
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 3
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host "已启动；LastTaskResult = $($info.LastTaskResult)"
}
