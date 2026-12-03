# ============================================================
# 小桌 Agent · 打绿色便携迁移包（解压 + setup.ps1 即可在新机运行）
# 用法： .\pack.ps1              含 models/ 的完整包（推荐迁移用）
#        .\pack.ps1 -NoModels    只打代码（小包，快速同步用）
# 输出： dist\xiaozhuo-agent-时间戳[(-nomodels)].zip
# 不包含：data/（身份库与记忆，用 migrate.ps1 单独导）、.venv、本机 config.yaml（含个人设置）
#          API Key 存在 data/ 的数据库里且为绑机加密，天然不会泄露到迁移包
# ============================================================
param([switch]$NoModels)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$stamp = Get-Date -Format 'yyyyMMdd-HHmm'
$dist = 'dist'
New-Item -ItemType Directory -Force -Path $dist | Out-Null

$stage = '.temp\pack-stage'
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $stage | Out-Null

# 复制代码与配置模板
Copy-Item 'src' (Join-Path $stage 'src') -Recurse
New-Item -ItemType Directory (Join-Path $stage 'config') | Out-Null
Copy-Item 'config\config.example.yaml' (Join-Path $stage 'config\config.example.yaml')
foreach ($f in @('setup.ps1','start.ps1','stop.ps1','pack.ps1','migrate.ps1','list_devices.ps1',
                 'download_models.ps1','push_to_cloud.ps1','pull_from_cloud.ps1','README.md','.gitignore',
                 'requirements-base.txt','requirements-gpu-cu121.txt','requirements-gpu-cu128.txt')) {
    if (Test-Path $f) { Copy-Item $f (Join-Path $stage $f) }
}
if (-not $NoModels -and (Test-Path 'models')) {
    Write-Host "打包 models/（体积较大，请稍候）..."
    Copy-Item 'models' (Join-Path $stage 'models') -Recurse
}

# 清理缓存与运行时垃圾
Get-ChildItem $stage -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem $stage -Recurse -Include '*.pid','*.log' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

$out = Join-Path $dist ("xiaozhuo-agent-$stamp" + $(if ($NoModels) { '-nomodels' }) + '.zip')
if (Test-Path $out) { Remove-Item $out -Force }
Compress-Archive -Path "$stage\*" -DestinationPath $out
Remove-Item $stage -Recurse -Force

$mb = [math]::round((Get-Item $out).Length / 1MB, 2)
Write-Host ""
Write-Host "打包完成: $out ($mb MB)" -ForegroundColor Green
Write-Host "新机使用：解压 → 运行 setup.ps1 → 运行 start.ps1 → 浏览器打开 localhost:8100"
if (-not $NoModels) { Write-Host "（models/ 已包含，新机不重新下载模型）" }
Write-Host "身份库/记忆档案迁移：本机 .\migrate.ps1 Export → 新机 .\migrate.ps1 Import -ZipPath <文件>"
