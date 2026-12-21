# Dot-source from PowerShell. Keep the reader and GPU Python environments separate.
$BookRoot = Split-Path -Parent $PSScriptRoot
$env:NOVEL_TTS_HOME = Join-Path $BookRoot 'synthesis'
if (!$env:EBOOK_TTS_DATA_DIR) {
    $dataRoot = if ($env:EBOOK_DATA_DIR) { $env:EBOOK_DATA_DIR } else { Join-Path $BookRoot 'data' }
    $env:EBOOK_TTS_DATA_DIR = Join-Path $dataRoot 'synthesis'
}
$env:EBOOK_TTS_DATA_DIR = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:EBOOK_TTS_DATA_DIR)
$env:NOVEL_TTS_DATA_DIR = $env:EBOOK_TTS_DATA_DIR
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$cacheRoot = Join-Path $env:EBOOK_TTS_DATA_DIR 'cache_dir'
$env:NOVEL_TTS_CACHE_DIR = $cacheRoot
$env:NOVEL_TTS_TMP = Join-Path $env:EBOOK_TTS_DATA_DIR 'tmp'
$env:NOVEL_TTS_EXPORTS = Join-Path $env:EBOOK_TTS_DATA_DIR 'exports'
$env:NOVEL_TTS_BACKUPS = Join-Path $env:EBOOK_TTS_DATA_DIR 'backups'
New-Item -ItemType Directory -Force -Path $env:NOVEL_TTS_TMP,$cacheRoot | Out-Null
$env:TMP = $env:TEMP = $env:TMPDIR = $env:NOVEL_TTS_TMP
$cacheNames = @{
    PIP_CACHE_DIR='pip'; UV_CACHE_DIR='uv'; HF_HOME='hf'; HUGGINGFACE_HUB_CACHE='hf\hub'
    MODELSCOPE_CACHE='modelscope'; TORCH_HOME='torch'; TORCH_EXTENSIONS_DIR='torch_ext'
    TORCHINDUCTOR_CACHE_DIR='torchinductor'; TRITON_CACHE_DIR='triton'
    CUDA_CACHE_PATH='cuda'; MPLCONFIGDIR='matplotlib'; npm_config_cache='npm'; PNPM_HOME='pnpm'
}
foreach ($key in $cacheNames.Keys) {
    Set-Item -Path "Env:$key" -Value (Join-Path $cacheRoot $cacheNames[$key])
}
if (!$env:EBOOK_TTS_PYTHON) {
    $candidates = @(
        (Join-Path $env:NOVEL_TTS_HOME '.venv\Scripts\python.exe')
        (Join-Path (Split-Path -Parent $BookRoot) 'novel-tts-mac\.venv\Scripts\python.exe')
        $env:NOVEL_TTS_PYTHON
        'F:\code\TrainModel\.venv\Scripts\python.exe'
    )
    $env:EBOOK_TTS_PYTHON = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
}
$env:NOVEL_TTS_PYTHON = $env:EBOOK_TTS_PYTHON
if (!$env:NOVEL_TTS_FFMPEG) {
    $ff = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    if ($ff) { $env:NOVEL_TTS_FFMPEG = $ff.Source }
}
Write-Host "[env] TTS Python = $env:EBOOK_TTS_PYTHON"
Write-Host "[env] TTS data   = $env:EBOOK_TTS_DATA_DIR"
