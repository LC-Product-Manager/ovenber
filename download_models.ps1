# ============================================================
# 小桌 Agent · 模型下载器（新机 clone 后运行一次，或模型缺失时补齐）
# 用法： .\download_models.ps1              全部模型（人脸 + 语音）
#        .\download_models.ps1 -FaceOnly   只下人脸（Step 1）
# 说明：全部走 modelscope / GitHub 国内镜像，模型统一落项目 models/（不进用户目录缓存）
# ============================================================
param([switch]$FaceOnly)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }  # venv 未建时用系统 python
Write-Host "=== 小桌 Agent 模型下载器 ===" -ForegroundColor Cyan

# ---------- 1) 人脸模型（YuNet + SFace，共约 37MB） ----------
$faceDir = 'models\face'
New-Item -ItemType Directory -Force -Path $faceDir | Out-Null
$yunetOk = Test-Path (Join-Path $faceDir 'yunet.onnx')
$sfaceOk = Test-Path (Join-Path $faceDir 'sface.onnx')
if (-not ($yunetOk -and $sfaceOk)) {
    Write-Host "[1/2] 人脸模型（YuNet 232KB + SFace 37MB）..."
    $mirrors = @('', 'https://gh-proxy.com/', 'https://ghproxy.net/')
    $files = @(
        @{ u = 'https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx'; d = 'yunet.onnx' },
        @{ u = 'https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx'; d = 'sface.onnx' }
    )
    foreach ($f in $files) {
        $dst = Join-Path $faceDir $f.d
        if (Test-Path $dst) { continue }
        $done = $false
        foreach ($m in $mirrors) {
            try {
                Invoke-WebRequest -UseBasicParsing -Uri ($m + $f.u) -OutFile $dst -TimeoutSec 300
                if ((Get-Item $dst).Length -gt 200KB) { Write-Host "  ✓ $($f.d) ok" -ForegroundColor Green; $done = $true; break }
                Remove-Item $dst -Force -ErrorAction SilentlyContinue
            } catch { }
        }
        if (-not $done) { throw "$($f.d) 下载失败（网络问题，稍后重跑本脚本，已下的不会重复下）" }
    }
} else {
    Write-Host "[1/2] 人脸模型已存在，跳过" -ForegroundColor Green
}

if ($FaceOnly) { Write-Host "`n人脸模型就绪。声纹/感知语音模型需要时去掉 -FaceOnly 再跑。" -ForegroundColor Green; exit 0 }

# ---------- 2) 声纹模型（CAM++ 28MB，Step 3） ----------
$vpBin = 'models\voice\campplus.bin'
if (-not (Test-Path $vpBin)) {
    Write-Host "[2/3] 声纹模型 CAM++（modelscope）..."
    New-Item -ItemType Directory -Force -Path 'models\voice' | Out-Null
    $env:MODELSCOPE_CACHE = Join-Path $PSScriptRoot 'models\modelscope'
    & $py -c "from modelscope.hub.snapshot_download import snapshot_download; snapshot_download('iic/speech_campplus_sv_zh-cn_16k-common')"
    if ($LASTEXITCODE -ne 0) { throw "声纹模型下载失败（重跑续传）" }
    $snap = Get-ChildItem 'models\modelscope' -Recurse -Filter 'campplus_cn_common.bin' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($snap) { Copy-Item $snap.FullName $vpBin -Force }
    if (-not (Test-Path $vpBin)) { throw "campplus.bin 未落地，请重跑" }
    Write-Host "  ✓ campplus.bin ok" -ForegroundColor Green
} else {
    Write-Host "[2/3] 声纹模型已存在，跳过" -ForegroundColor Green
}

# ---------- 3) 语音模型（SenseVoice-Small，约 937MB，走 modelscope 国内 CDN） ----------
Write-Host "[3/3] 语音模型 SenseVoice-Small（937MB，支持断点续传由 modelscope 处理）..."
$env:MODELSCOPE_CACHE = Join-Path $PSScriptRoot 'models\modelscope'
& $py -c "from modelscope.hub.snapshot_download import snapshot_download; p = snapshot_download('iic/SenseVoiceSmall'); print('SENSEVOICE_PATH=' + p)"
if ($LASTEXITCODE -ne 0) { throw "SenseVoice 下载失败（重跑本脚本即可续传）" }
Write-Host "  ✓ SenseVoice-Small ok" -ForegroundColor Green

Write-Host "`n=== 全部模型就绪 → 运行 .\start.ps1 ===" -ForegroundColor Green
