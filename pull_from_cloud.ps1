# ============================================================
# 小桌 Agent · 从云端拉取（另一台电脑上同步本机的代码改动）
# 用法： .\pull_from_cloud.ps1                 # 拉取（新机自动装绿色版git）
#        .\pull_from_cloud.ps1 -Restart       # 拉取后自动 stop+start 重启服务
# 前提：令牌在本机 .tools\cloud_token.txt（与推送机相同的令牌）
# ============================================================
param([switch]$Restart)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# ---------- 确保 git（与 push 脚本同一套逻辑） ----------
function _ensure_git {
    if (Test-Path '.tools\git\cmd\git.exe') { return (Resolve-Path '.tools\git\cmd\git.exe').Path }
    $sys = Get-Command git -CommandType Application -ErrorAction SilentlyContinue
    if ($sys) { return $sys.Source }
    Write-Host "本机无 git，自动下载绿色版 MinGit（约44MB）..."
    New-Item -ItemType Directory -Force -Path '.tools\git' | Out-Null
    $dst = '.temp\MinGit.zip'
    New-Item -ItemType Directory -Force -Path '.temp' | Out-Null
    $mirrors = @(
        'https://mirrors.huaweicloud.com/git-for-windows/v2.45.2.windows.1/MinGit-2.45.2-64-bit.zip',
        'https://registry.npmmirror.com/-/binary/git-for-windows/v2.45.2.windows.1/MinGit-2.45.2-64-bit.zip'
    )
    foreach ($m in $mirrors) {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $m -OutFile $dst -TimeoutSec 300
            if ((Get-Item $dst).Length -gt 10MB) {
                Expand-Archive -Path $dst -DestinationPath '.tools\git' -Force
                if (Test-Path '.tools\git\cmd\git.exe') { break }
            }
        } catch { }
    }
    if (-not (Test-Path '.tools\git\cmd\git.exe')) { throw "MinGit 下载失败 —— 请手动解压 MinGit 到 .tools\git" }
    return (Resolve-Path '.tools\git\cmd\git.exe').Path
}

$git = _ensure_git
$tokFile = '.tools\cloud_token.txt'
$remoteFile = 'config\cloud_remote.txt'

# ---------- 凭据：令牌源 → git store（与 push_to_cloud.ps1 同一约定，无PATH依赖） ----------
function _store_args {
    $tLines = @(Get-Content $tokFile -Encoding UTF8 | Where-Object { $_.Trim() })
    $gUser = 'git'
    $gTok = ''
    if ($tLines.Count -ge 2) { $gUser = $tLines[0].Trim(); $gTok = $tLines[-1].Trim() }
    elseif ($tLines.Count -eq 1) { $gTok = $tLines[0].Trim() }
    if (-not $gTok) { throw "令牌文件为空：.tools\cloud_token.txt" }
    $storeFile = Join-Path $PSScriptRoot '.tools\git_store.txt'
    ("username=" + $gUser + "`npassword=" + $gTok) | Set-Content -Path $storeFile -NoNewline -Encoding UTF8
    $storeArg = 'store --file=' + ($storeFile -replace '\\', '/')
    return @('-c', "credential.helper=$storeArg")
}

# ---------- 首次（本机还没有.git）：从 config\cloud_remote.txt 克隆 ----------
if (-not (Test-Path '.git')) {
    if (-not (Test-Path $remoteFile)) {
        throw "首次使用请带 -Url：.\pull_from_cloud.ps1 -Url https://gitee.com/用户名/xiaozhuo-agent.git"
    }
    $Url = (Get-Content $remoteFile -Raw).Trim()
    if (-not (Test-Path $tokFile)) {
        throw "缺少令牌文件 .tools\cloud_token.txt（从推送机复制，或到 GitHub 生成自己的 PAT）"
    }
    $srv = _store_args
    Write-Host "首次拉取：clone $Url ..."
    Push-Location (Split-Path $PSScriptRoot)
    & $git @($srv + @('clone', $Url, (Split-Path $PSScriptRoot -Leaf)))
    Pop-Location
    # clone 到了父目录同名文件夹 → 内容并入当前目录
    $tmp = Join-Path (Split-Path $PSScriptRoot) (Split-Path $PSScriptRoot -Leaf)
    if ((Test-Path $tmp) -and ($tmp -ne $PSScriptRoot)) {
        Get-ChildItem $tmp -Force | ForEach-Object { Move-Item $_.FullName $PSScriptRoot -Force }
        Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (-not (Test-Path '.git')) { throw "clone 失败 —— 检查网络/令牌/地址" }
    Write-Host "✓ 已取回全部代码" -ForegroundColor Green
} else {
    # ---------- 常规：fetch + 快进合并 ----------
    $gitArgs = @()
    if (Test-Path $tokFile) { $gitArgs = _store_args }
    Write-Host "拉取云端更新 ..."
    & $git @gitArgs fetch origin
    if ($LASTEXITCODE -ne 0) { throw "fetch 失败（网络/令牌）" }
    & $git @gitArgs merge --ff-only origin/main
    if ($LASTEXITCODE -ne 0) {
        & $git status --porcelain
        throw "存在本地改动与云端冲突 —— 请先 .\push_to_cloud.ps1 或手动处理后再拉"
    }
    & $git @gitArgs log -1 --oneline | ForEach-Object { Write-Host "  当前版本: $_" -ForegroundColor Cyan }
}

# ---------- 依赖与模型缺失提示（新机首拉时引导） ----------
if (-not (Test-Path '.venv')) {
    Write-Host "`n本机还没装环境 → 依次运行：" -ForegroundColor Yellow
    Write-Host "  .\setup.ps1 -Gpu  →  .\download_models.ps1  →  .\start.ps1"
} elseif (-not (Test-Path 'models\modelscope')) {
    Write-Host "`n语音模型未下载 → 运行 .\download_models.ps1（人脸缺失会自动补）" -ForegroundColor Yellow
}

# ---------- 可选重启 ----------
if ($Restart) {
    Write-Host "重启服务 ..."
    & .\stop.ps1
    & .\start.ps1
}
Write-Host "✓ 同步完成" -ForegroundColor Green
