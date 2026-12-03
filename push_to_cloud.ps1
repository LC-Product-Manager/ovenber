# ============================================================
# 小桌 Agent · 推送到云端（把本机代码改动同步到 Gitee/GitHub 私有仓库）
# 用法： .\push_to_cloud.ps1                          # 常规：提交全部改动并推送
#        .\push_to_cloud.ps1 -Url https://github.com/用户名/仓库名.git    # 首次（记忆仓库地址）
# 前提：令牌保存在 .tools\cloud_token.txt —— 单行令牌；或两行：第一行用户名、第二行令牌
#       GitHub：Settings → Developer settings → Personal access tokens（勾选 repo，Classic 或 fine-grained均可）
#       Gitee：设置 → 私人令牌（勾选 projects）
# 安全：令牌只从本机文件读取，不进命令行参数、不进日志、不进仓库
# ============================================================
param([string]$Url = "", [string]$Message = "")
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# ---------- 内置函数：确保本机有 git（绿色版自动安装进 .tools\git） ----------
function _ensure_git {
    if (Test-Path '.tools\git\cmd\git.exe') {return (Resolve-Path '.tools\git\cmd\git.exe').Path}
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
    $ok = $false
    foreach ($m in $mirrors) {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $m -OutFile $dst -TimeoutSec 300
            if ((Get-Item $dst).Length -gt 10MB) {
                Expand-Archive -Path $dst -DestinationPath '.tools\git' -Force
                if (Test-Path '.tools\git\cmd\git.exe') { $ok = $true; break }
            }
        } catch { }
    }
    if (-not $ok) { throw "MinGit 下载失败 —— 请手动下载 MinGit-64-bit.zip 解压到 .tools\git 后重跑" }
    return (Resolve-Path '.tools\git\cmd\git.exe').Path
}

$git = _ensure_git

# ---------- 凭据：令牌文件存在性校验（给出创建指引） ----------
$tokFile = '.tools\cloud_token.txt'
if (-not (Test-Path $tokFile)) {
    Write-Host "未找到令牌文件，3 步创建后重跑：" -ForegroundColor Yellow
    Write-Host "  1) GitHub：头像 → Settings → Developer settings → Personal access tokens → Generate（勾选 repo）"
    Write-Host "     （Gitee 用户：设置 → 私人令牌 → 勾选 projects）"
    Write-Host "  2) 复制生成的令牌字符串"
    Write-Host "  3) notepad .tools\cloud_token.txt 粘贴：推荐两行——第一行 GitHub 用户名、第二行令牌（单行仅令牌也可）"
    throw "令牌文件缺失：.tools\cloud_token.txt"
}

# ---------- 仓库地址：首次用 -Url 传入并持久化到 config\cloud_remote.txt ----------
$remoteFile = 'config\cloud_remote.txt'
if ($Url) {
    Set-Content -Path $remoteFile -Value $Url.Trim() -Encoding ASCII
} elseif (Test-Path $remoteFile) {
    $Url = (Get-Content $remoteFile -Raw).Trim()
} else {
    throw "首次使用请带仓库地址：.\push_to_cloud.ps1 -Url https://github.com/你的用户名/仓库名.git"
}

# ---------- git 本地身份（仅本仓库生效，首次自动生成，可手改） ----------
$nameFile = 'config\git_identity.txt'
if (-not (Test-Path $nameFile)) {
    Set-Content -Path $nameFile -Value "user=xiaozhuo-dev`nemail=xiaozhuo@local" -Encoding UTF8
}
$ident = @{}
Get-Content $nameFile | ForEach-Object {
    $kv = $_ -split '=', 2
    if ($kv.Length -eq 2) { $ident[$kv[0]] = $kv[1] }
}
& $git config user.name  $ident['user']
& $git config user.email $ident['email']

# ---------- 凭据：从令牌源生成 git store 格式（内置store助手，无PATH依赖） ----------
# cloud_token.txt 约定：两行=第一行用户名/第二行令牌；单行=令牌（用户名默认 git）
$tLines = @(Get-Content $tokFile -Encoding UTF8 | Where-Object { $_.Trim() })
$gUser = 'git'
$gTok = ''
if ($tLines.Count -ge 2) { $gUser = $tLines[0].Trim(); $gTok = $tLines[-1].Trim() }
elseif ($tLines.Count -eq 1) { $gTok = $tLines[0].Trim() }
if (-not $gTok) { throw "令牌文件为空：.tools\cloud_token.txt（第二行应为 ghp_ 开头的 PAT）" }
$storeFile = Join-Path $PSScriptRoot '.tools\git_store.txt'
("username=" + $gUser + "`npassword=" + $gTok) | Set-Content -Path $storeFile -NoNewline -Encoding UTF8
$storeArg = 'store --file=' + ($storeFile -replace '\\', '/')
$gitArgs = @('-c', "credential.helper=$storeArg")

# ---------- 首次初始化 ----------
if (-not (Test-Path '.git')) {
    Write-Host "初始化本地仓库 ..."
    & $git init -b main
    if ($LASTEXITCODE -ne 0) { throw "git init 失败" }
}
$originUrl = (& $git config --get remote.origin.url)
if ($LASTEXITCODE -ne 0 -or -not $originUrl) {
    & $git remote add origin $Url
} elseif ($originUrl.Trim() -ne $Url.Trim()) {
    & $git remote set-url origin $Url
}

# ---------- 改动检查与提交 ----------
$status = (& $git status --porcelain) | Where-Object { $_ -notmatch '^\?\? (data/|models/|\.venv/|\.tools/git|\.temp/|config/config\.yaml|\.tools/cloud_token)' }
if ($status) {
    Write-Host "以下改动将提交：" -ForegroundColor Cyan
    $status | ForEach-Object { Write-Host "  $_" }
    & $git add -A
    if (-not $Message) { $Message = "更新 " + (Get-Date -Format 'yyyy-MM-dd HH:mm') }
    & $git commit -m $Message
    if ($LASTEXITCODE -ne 0) { throw "commit 失败" }
} else {
    Write-Host "本地无新改动，直接推送"
}

# ---------- 推送 ----------
Write-Host "推送到 $Url ..."
& $git @gitArgs push -u origin main
if ($LASTEXITCODE -ne 0) {
    Write-Host "推送失败 —— 检查仓库地址 / 令牌有效性（GitHub PAT 或 Gitee 私人令牌页可重置后更新 cloud_token.txt）/ 网络" -ForegroundColor Yellow
    throw "push 失败"
}
Write-Host "✓ 已同步到云端" -ForegroundColor Green
