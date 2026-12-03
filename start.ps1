# ============================================================
# 小桌 Agent · 一键启动（大脑 + 感知端 + 打开控制台）
# 用法： .\start.ps1              全部启动并打开浏览器
#        .\start.ps1 -NoBrowser   不开浏览器
#        .\start.ps1 -BrainOnly   只启动大脑
# 停止： .\stop.ps1
# ============================================================
param([switch]$NoBrowser, [switch]$BrainOnly, [switch]$SensorOnly)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$vp = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $vp)) { throw "未找到 .venv，请先运行 .\setup.ps1" }

# 首次运行生成个人配置
if (-not (Test-Path 'config\config.yaml')) {
    Copy-Item 'config\config.example.yaml' 'config\config.yaml'
    Write-Host "已生成 config\config.yaml（可按需编辑 device.name 等静态项）"
}

# 从 config.yaml 读监听地址与端口（容错：读不到就默认）
$bindHost = '127.0.0.1'; $port = 8100
if (Test-Path 'config\config.yaml') {
    $lh = Select-String -Path 'config\config.yaml' -Pattern '^\s*host:\s*(\S+)' | Select-Object -First 1
    if ($lh) { $bindHost = $lh.Matches[0].Groups[1].Value }
    $lp = Select-String -Path 'config\config.yaml' -Pattern '^\s*port:\s*(\d+)' | Select-Object -First 1
    if ($lp) { $port = [int]$lp.Matches[0].Groups[1].Value }
}

$runDir = 'data\run'
New-Item -ItemType Directory -Force -Path $runDir | Out-Null

# 防僵尸：端口被占时拒绝启动（上次服务未停干净，先跑 stop.ps1）
if (-not $SensorOnly) {
    $busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if ($busy) {
        throw "端口 $port 已被占用（上次的服务可能还在运行）—— 请先运行 .\stop.ps1 再启动"
    }
}

if (-not $SensorOnly) {
    Write-Host "启动大脑（http://${bindHost}:$port）..."
    $brain = Start-Process -FilePath $vp `
        -ArgumentList @('-m','uvicorn','src.brain.server:app','--host',$bindHost,'--port',"$port") `
        -WorkingDirectory $PSScriptRoot -WindowStyle Minimized -PassThru
    Set-Content (Join-Path $runDir 'brain.pid') $brain.Id.ToString()

    # 等待健康检查通过（最多 20 秒）
    $ok = $false
    foreach ($i in 1..40) {
        Start-Sleep -Milliseconds 500
        try {
            $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/api/health" -TimeoutSec 2
            if ($r.StatusCode -eq 200) { $ok = $true; break }
        } catch { }
    }
    if ($ok) { Write-Host "大脑就绪 (pid $($brain.Id))" -ForegroundColor Green }
    else { throw "大脑 20 秒内未就绪 —— 请查看弹出的最小化窗口中的报错信息" }
}

if (-not $BrainOnly) {
    Write-Host "启动感知端..."
    $sensor = Start-Process -FilePath $vp -ArgumentList @('-m','src.sensor.main') `
        -WorkingDirectory $PSScriptRoot -WindowStyle Minimized -PassThru
    Set-Content (Join-Path $runDir 'sensor.pid') $sensor.Id.ToString()
    Write-Host "感知端已启动 (pid $($sensor.Id))" -ForegroundColor Green
}

$openHost = '127.0.0.1'
if ($bindHost -notin @('0.0.0.0','127.0.0.1','localhost')) { $openHost = $bindHost }
if (-not $NoBrowser) { Start-Process "http://${openHost}:$port" }

Write-Host ""
Write-Host "完成。管理控制台: http://${openHost}:$port （停止：.\stop.ps1）" -ForegroundColor Green
