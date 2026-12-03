# ============================================================
# 小桌 Agent · 身份库/记忆数据导出导入（跨机搬家用）
# 用法： .\migrate.ps1 Export                                  导出 data/ 到 dist\
#        .\migrate.ps1 Import -ZipPath dist\xiaozhuo-data-xxx.zip
#        （Import 需确认输入 yes，或加 -Force 跳过确认）
# 说明：建议先 .\stop.ps1 再做导入导出；API Key 为绑机加密，导入后需在新机管理窗口重填
# ============================================================
param(
    [Parameter(Mandatory = $true)][ValidateSet('Export', 'Import')][string]$Action,
    [string]$ZipPath = "",
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if ($Action -eq 'Export') {
    if (-not (Test-Path 'data')) { throw "data 目录不存在，还没有可导出的数据" }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmm'
    New-Item -ItemType Directory -Force -Path 'dist' | Out-Null
    $zip = "dist\xiaozhuo-data-$stamp.zip"
    if (Test-Path $zip) { Remove-Item $zip -Force }

    # 舞台副本：剔除运行时文件（pid/日志/临时）
    $tmp = '.temp\mig-stage'
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    New-Item -ItemType Directory $tmp | Out-Null
    Copy-Item 'data' (Join-Path $tmp 'data') -Recurse
    $runDir = Join-Path $tmp 'data\run'
    if (Test-Path $runDir) { Remove-Item $runDir -Recurse -Force }
    Get-ChildItem $tmp -Recurse -Include '*.pid','*.log' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

    Compress-Archive -Path "$tmp\data" -DestinationPath $zip
    Remove-Item $tmp -Recurse -Force
    $mb = [math]::round((Get-Item $zip).Length / 1MB, 2)
    Write-Host "导出完成: $zip ($mb MB)" -ForegroundColor Green
    Write-Host "内含：身份库（人脸/声纹特征）· 记忆档案 · 动态配置 · 事件审计"
    Write-Host "注意：API Key 为绑机加密，新机导入后请在管理窗口 → 模型接入 重填一次"
} else {
    if (-not $ZipPath -or -not (Test-Path $ZipPath)) { throw "请通过 -ZipPath 指定数据包路径" }
    if (-not $Force) {
        $a = Read-Host "将用 [$ZipPath] 的内容覆盖本项目 data\（重要数据建议先备份）。确认输入 yes"
        if ($a -ne 'yes') { Write-Host "已取消"; exit 0 }
    }
    $tmp = '.temp\mig-imp'
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    Expand-Archive -Path $ZipPath -DestinationPath $tmp -Force
    $src = Join-Path $tmp 'data'
    if (-not (Test-Path $src)) { $src = $tmp }
    New-Item -ItemType Directory -Force -Path 'data' | Out-Null
    Copy-Item "$src\*" 'data' -Recurse -Force
    Remove-Item $tmp -Recurse -Force
    Write-Host "导入完成。API Key 请在管理窗口 → 模型接入 重填" -ForegroundColor Green
}
