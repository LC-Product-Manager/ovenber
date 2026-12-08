# ============================================================
# 小桌 Agent · 开机静默启动（被 autostart_on.ps1 的 Run 键调用）
# 行为：不弹浏览器、最小化窗口启动大脑+感知端；已在跑就跳过（幂等）
# ============================================================
$ErrorActionPreference = 'Continue'
Set-Location $PSScriptRoot
$log = Join-Path $PSScriptRoot 'data\run\autostart.log'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] autostart 触发" | Add-Content -Path $log -Encoding UTF8

# 已在跑：不重复拉起（用户手动开的也算）；但桌宠进程不在时单独补拉（-PetOnly 幂等）
$busy = Get-NetTCPConnection -LocalPort 8100 -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    "[$(Get-Date -Format 'HH:mm:ss')] 8100 已在监听（pid $($busy[0].OwningProcess)）" | Add-Content -Path $log -Encoding UTF8
    $petRunning = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'src\.pet\.main' }
    if (-not $petRunning) {
        "[$(Get-Date -Format 'HH:mm:ss')] 桌宠不在 → PetOnly 补拉" | Add-Content -Path $log -Encoding UTF8
        & (Join-Path $PSScriptRoot 'start.ps1') -PetOnly *>> $log
    } else {
        "[$(Get-Date -Format 'HH:mm:ss')] 桌宠已在跑，全部跳过" | Add-Content -Path $log -Encoding UTF8
    }
    exit 0
}

try {
    & (Join-Path $PSScriptRoot 'start.ps1') -NoBrowser *>> $log
    "[$(Get-Date -Format 'HH:mm:ss')] 启动脚本执行完成" | Add-Content -Path $log -Encoding UTF8
} catch {
    "[$(Get-Date -Format 'HH:mm:ss')] 启动失败：$_" | Add-Content -Path $log -Encoding UTF8
}
