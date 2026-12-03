# ============================================================
# 小桌 Agent · 列出本机麦克风/摄像头（填 config.yaml 用）
# 用法： .\list_devices.ps1
# ============================================================
$ErrorActionPreference = 'Continue'
Set-Location $PSScriptRoot
Write-Host "=== 音频/摄像头设备清单 ===" -ForegroundColor Cyan
Write-Host ""
Write-Host "—— WMI 粗略清单（无需任何依赖）——"
Get-CimInstance Win32_PnPEntity -ErrorAction SilentlyContinue |
    Where-Object { $_.PNPClass -match 'Camera|MEDIA' } |
    ForEach-Object { Write-Host ("  [{0}] {1}" -f $_.PNPClass, $_.Name) }

$vp = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (Test-Path $vp) {
    Write-Host ""
    Write-Host "—— 精确清单（索引号/分辨率；需 Phase 1 音频视觉依赖）——"
    & $vp -m src.common.list_devices
} else {
    Write-Host ""
    Write-Host "（尚未 setup；精确清单装好 Phase 1 依赖后可用）"
}
Write-Host ""
Write-Host "提示：笔记本麦克风/摄像头一般用默认值 auto 即可；外接设备时把名字或序号填进 config.yaml 的 device.audio / device.camera"
