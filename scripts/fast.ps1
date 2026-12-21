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
    throw "Missing Python: $projectPython. Check the copied .venv folder."
}
$env:EBOOK_TTS_LOCAL_HOST = if ($Lan) { '0.0.0.0' } else { '127.0.0.1' }
$env:EBOOK_TTS_LOCAL_PORT = "$Port"
# PowerShell may be allowed to create directories even when Python is not.
$roots = @($env:EBOOK_TTS_GPU_CACHE, $env:NOVEL_TTS_CACHE_DIR)
if ($env:LOCALAPPDATA) { $roots += (Join-Path $env:LOCALAPPDATA 'EBookTTS\GPUCache') }
$gpuRoot = $null
$createdRoot = $null
foreach ($candidate in $roots) {
    if (!$candidate) { continue }
    try {
        $candidate = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($candidate)
        $compiler = Join-Path $candidate 'torchinductor'
        [System.IO.Directory]::CreateDirectory((Join-Path $compiler 'dynamo')) | Out-Null
        if (!$createdRoot) { $createdRoot = $candidate }
    } catch {
        Write-Warning "PowerShell mkdir failed at $candidate - $_"
        continue
    }
    $probe = & $env:EBOOK_TTS_PYTHON -B (Join-Path $PSScriptRoot 'tts_cache_path.py') $compiler
    if ($LASTEXITCODE -ne 0) { throw 'Could not run the Python cache diagnostic.' }
    if ($probe -eq 'OK') { $gpuRoot = $candidate; break }
    Write-Warning "Python write test at $compiler - $probe"
}
if (!$gpuRoot) {
    Write-Warning 'Cache probe failed. Continuing with the actual PyTorch import.'
    $gpuRoot = $createdRoot
}
if ($gpuRoot) {
    $env:TORCHINDUCTOR_CACHE_DIR = Join-Path $gpuRoot 'torchinductor'
    $env:TRITON_CACHE_DIR = Join-Path $gpuRoot 'triton'
    $env:TORCH_EXTENSIONS_DIR = Join-Path $gpuRoot 'torch_ext'
    $env:CUDA_CACHE_PATH = Join-Path $gpuRoot 'cuda'
    Write-Host "[fast] Torch cache = $gpuRoot"
}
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
