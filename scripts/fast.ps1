# Run the combined app, retaining the local service controls in /manage.
[CmdletBinding()]
param(
    [ValidateRange(1,32)][int]$BatchSize = 32,
    [ValidateRange(1,65535)][int]$Port = 8787,
    [ValidateRange(1,65535)][int]$WebPort = 8111,
    [ValidateRange(1,200000)][int]$GraphFrames = 40000,
    [switch]$Lan,
    [switch]$CheckOnly,
    [switch]$Detach
)
$ErrorActionPreference = 'Stop'
if ($Port -eq $WebPort) { throw 'WebPort and Port must differ.' }
. (Join-Path $PSScriptRoot 'env.ps1')
if (!$env:EBOOK_TTS_PYTHON -or !(Test-Path -LiteralPath $env:EBOOK_TTS_PYTHON -PathType Leaf)) {
    throw 'Set EBOOK_TTS_PYTHON to the existing CUDA environment python.exe. See README.md.'
}
$env:EBOOK_TTS_LOCAL_HOST = if ($Lan) { '0.0.0.0' } else { '127.0.0.1' }
$env:EBOOK_TTS_LOCAL_PORT = "$Port"
$env:NOVEL_TTS_ENGINE = 'qwen3tts'
$env:NOVEL_TTS_GPU_GRAPH = '1'
$env:NOVEL_TTS_GRAPH_MAX_FRAMES = "$GraphFrames"
$env:NOVEL_TTS_BATCH_SIZE = "$BatchSize"
$env:NOVEL_TTS_WARMUP_SYNTH = '1'
$env:NOVEL_TTS_NO_GC = '1'
$env:NOVEL_TTS_READER_USE_CACHE = '0'
Write-Host "[fast] web=127.0.0.1:$WebPort tts=$($env:EBOOK_TTS_LOCAL_HOST):$Port batch=$BatchSize graph_frames=$GraphFrames"
& $env:EBOOK_TTS_PYTHON -B (Join-Path $PSScriptRoot 'check_tts.py')
if ($LASTEXITCODE -ne 0) { throw 'GPU environment check failed. See the error above.' }
if ($CheckOnly) { return }
if ($Detach) {
    Start-Process -FilePath $env:ComSpec -WorkingDirectory $BookRoot -ArgumentList "/d /c start.bat --host 127.0.0.1 --port $WebPort --tts"
} else {
    & (Join-Path $BookRoot 'start.bat') --host 127.0.0.1 --port $WebPort --tts
}
