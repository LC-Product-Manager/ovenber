# ============================================================
# 小桌 Agent · 内部重启脚本（自我修改专用，由 code_task.py 以分离进程调度）
# 流程：延迟12秒（让本轮对话回复先发完）→ stop → start → 健康检查
#       失败 → 回滚该任务全部文件 → 再 start 兜底
# 用法：powershell -File internal_restart.ps1 -TaskId <ct-xxx>
# 注意：本脚本属于启动链（.ps1），小桌自身不允许修改它。
# ============================================================
param(
    [Parameter(Mandatory = $true)][string]$TaskId
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$vp = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$log = @()
function Log($m) { $script:log += $m; Write-Host "[restart] $m" }

Log "开始：任务 $TaskId，先等 12 秒（让回复先说完）"
Start-Sleep -Seconds 12

function Stop-Stack {
    try { & .\stop.ps1 | Out-Null; Log "stop 完成" }
    catch { Log "stop 异常（继续）: $($_.Exception.Message)" }
}

function Start-Stack {
    # 返回 $true/$false；start.ps1 内部会等 /api/health
    try { & .\start.ps1 -NoBrowser | Out-Null; return $true }
    catch { Log "start 失败: $($_.Exception.Message)"; return $false }
}

Stop-Stack
$ok = Start-Stack
if (-not $ok) {
    Log "首次启动失败，回滚任务 $TaskId 的全部改动"
    & $vp -m src.brain.code_task --rollback $TaskId | Out-Null
    Log "已回滚，二次启动"
    Stop-Stack
    Start-Stack | Out-Null
    Log "结束（回滚路径）"
} else {
    Log "启动成功"
}
# 关键步骤写审计（直接过 python，避免 PowerShell 拼 JSON 出错）
try {
    & $vp -c "import sys; sys.path.insert(0,'.'); from src.brain import db; db.log_event('internal_restart', {'task': '$TaskId', 'ok': $(if ($ok) {'True'} else {'False'})})" | Out-Null
} catch { }
exit 0
