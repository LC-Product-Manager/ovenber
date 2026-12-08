# ============================================================
# 小桌 Agent · 停止全部进程
# 策略：① pid 文件精准停止 ② 命令行特征扫描兜底（防 venv 转发器被杀后
#       子进程变孤儿占端口/占摄像头）③ 端口属主最终校验
# 用法： .\stop.ps1
# ============================================================
$ErrorActionPreference = 'Continue'
Set-Location $PSScriptRoot
$runDir = 'data\run'

foreach ($name in @('pet', 'sensor', 'brain')) {   # pet 先停：防守护线程把刚停的服务又拉活
    $f = Join-Path $runDir "$name.pid"
    if (Test-Path $f) {
        $procId = [int]((Get-Content $f -Raw).Trim())
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }
        Remove-Item $f -ErrorAction SilentlyContinue
        Write-Host "$name (pid $procId) 停止指令已发"
    }
}

# —— 特征扫描：本项目全部 python 进程（启动器+真实进程成对清理，防孤儿） ——
$targets = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'src\.brain\.server|src\.sensor\.main|src\.pet\.main' }
$n = 0
foreach ($t in @($targets)) {
    taskkill.exe /PID $t.ProcessId /T /F 2>&1 | Out-Null
    $n++
}
Start-Sleep -Seconds 2
# 二次复查
$targets2 = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'src\.brain\.server|src\.sensor\.main|src\.pet\.main' }
foreach ($t in @($targets2)) {
    taskkill.exe /PID $t.ProcessId /T /F 2>&1 | Out-Null
    $n++
}
Start-Sleep -Seconds 1

# —— 端口校验 ——
$port = 8100
if (Test-Path 'config\config.yaml') {
    $lp = Select-String -Path 'config\config.yaml' -Pattern '^\s*port:\s*(\d+)' | Select-Object -First 1
    if ($lp) { $port = [int]$lp.Matches[0].Groups[1].Value }
}
$left = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($left) {
    foreach ($c in $left) {
        $owner = $c.OwningProcess
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $owner" -ErrorAction SilentlyContinue
        if ($proc -and ([string]$proc.CommandLine) -match 'uvicorn') {
            taskkill.exe /PID $owner /T /F 2>&1 | Out-Null
            Write-Host "按端口清理残留 pid $owner" -ForegroundColor Yellow
        }
    }
    Start-Sleep -Seconds 1
}

if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    Write-Warning "端口 $port 仍被占用，请在任务管理器检查 python.exe"
} else {
    Write-Host "清理完成（特征清扫 $n 个进程），端口 $port 已释放" -ForegroundColor Green
}
