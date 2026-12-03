# ============================================================
# 小桌 Agent · 一键环境安装（新机/重装时运行一次）
# 用法： .\setup.ps1              基础安装
#        .\setup.ps1 -Gpu         基础 + GPU 档依赖（Phase 1 模型阶段用）
#        .\setup.ps1 -Mirror https://pypi.tuna.tsinghua.edu.cn/simple  下载慢时用国内镜像
# ============================================================
param([switch]$Gpu, [string]$Mirror = "")
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
Write-Host "=== xiaozhuo-agent 环境安装 ===" -ForegroundColor Cyan

# 1) Python 版本
$ver = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
if (-not $ver -or $LASTEXITCODE -ne 0) { throw "未找到 python，请先安装 Python 3.10~3.12 并加入 PATH" }
$pver = [version]$ver
if ($pver -lt [version]'3.10' -or $pver -ge [version]'3.13') {
    Write-Warning "Python $ver 不在 3.10~3.12 推荐区间，可能出现个别包无预编译轮子，继续安装"
} else {
    Write-Host "Python $ver OK"
}

# 2) 独立 venv（不污染系统环境）
if (-not (Test-Path '.venv')) {
    Write-Host "创建虚拟环境 .venv ..."
    & python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "venv 创建失败" }
}
$vp = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$piArgs = @()
if ($Mirror) { $piArgs = @('-i', $Mirror) }

# 3) 基础依赖
& $vp -m pip install --upgrade pip --quiet @piArgs
if ($LASTEXITCODE -ne 0 -and -not $Mirror) {
    Write-Host "默认源安装失败，自动切换清华镜像重试 ..."
    $piArgs = @('-i', 'https://pypi.tuna.tsinghua.edu.cn/simple')
    & $vp -m pip install --upgrade pip --quiet @piArgs
}
Write-Host "安装基础依赖（requirements-base.txt）..."
& $vp -m pip install -r requirements-base.txt @piArgs
if ($LASTEXITCODE -ne 0) { throw "基础依赖安装失败（可加 -Mirror 参数换镜像重试）" }

# 4) GPU 档位探测（cu121 vs cu128：RTX 50 系必须 cu128）
$gpuFile = ''
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) {
    $cap = (& $smi.Source --query-gpu=compute_cap --format=csv,noheader 2>$null | Select-Object -First 1)
    if ($cap) {
        $major = [int]($cap.Trim().Split('.')[0])
        if ($major -ge 12) { $gpuFile = 'requirements-gpu-cu128.txt'; $gpuNote = 'RTX 50 系（Blackwell）' }
        else               { $gpuFile = 'requirements-gpu-cu121.txt'; $gpuNote = 'RTX 20/30/40 系' }
        Write-Host ("检测到 N 卡 compute_cap {0}（{1}）→ GPU 依赖档: {2}" -f $cap.Trim(), $gpuNote, $gpuFile)
    }
} else {
    Write-Host "未检测到 N 卡（或 nvidia-smi 不在 PATH）→ 后续以 CPU 模式运行"
}
if ($Gpu -and $gpuFile) {
    Write-Host "安装 GPU 依赖 $gpuFile（体积较大，耐心等待）..."
    & $vp -m pip install -r $gpuFile @piArgs
    if ($LASTEXITCODE -ne 0) { throw "GPU 依赖安装失败" }
} elseif ($gpuFile) {
    Write-Host "（GPU 依赖为 Phase 1 模型阶段才需要；届时运行：.venv\Scripts\python.exe -m pip install -r $gpuFile）"
}

# 5) 环境自检
Write-Host ""
Write-Host "=== 环境自检 ===" -ForegroundColor Cyan
& $vp -m src.common.selfcheck
if ($LASTEXITCODE -ne 0) { throw "自检未通过，按上方 FAIL 项处理" }

Write-Host ""
Write-Host "安装完成。下一步：.\start.ps1" -ForegroundColor Green
