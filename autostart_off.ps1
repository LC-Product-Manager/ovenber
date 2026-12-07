# ============================================================
# 小桌 Agent · 取消开机自启
# ============================================================
$ErrorActionPreference = 'Continue'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'XiaoZhuoAgent'
if (Get-ItemProperty -Path $runKey -Name $name -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $runKey -Name $name
    Write-Host "已移除开机自启：$name" -ForegroundColor Green
} else {
    Write-Host "未找到 $name 自启项（本来就没开）"
}
