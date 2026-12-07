# ============================================================
# 小桌 Agent · 开机自动启动（静默，最小化窗口）
# 注册 HKCU Run 键：用户登录即拉起 .\start_quiet.ps1（-NoBrowser -AutoStartQ）
# 用法： .\autostart_on.ps1    开启
#        .\autostart_off.ps1   关闭（或控制台设置页开关）
# ============================================================
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'XiaoZhuoAgent'
$script = Join-Path $PSScriptRoot 'start_quiet.ps1'

if (-not (Test-Path $script)) { throw "缺 start_quiet.ps1" }

# 日志目录
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot 'data\run') | Out-Null

$cmd = "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
Set-ItemProperty -Path $runKey -Name $name -Value $cmd
Write-Host "已写入开机自启：$name" -ForegroundColor Green
Write-Host "  命令：$cmd"
Write-Host "验证：Get-ItemProperty '$runKey' -Name $name"