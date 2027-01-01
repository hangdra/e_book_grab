param()

$ErrorActionPreference = 'Stop'
$Root = [System.IO.Path]::GetFullPath((Split-Path -Parent $MyInvocation.MyCommand.Path))
$Root = $Root.TrimEnd('\')
$RootPattern = [regex]::Escape($Root)
$PidFile = Join-Path $Root 'run\server.pid'
$StateFile = Join-Path $Root 'run\server.json'
$Port = 0
$PortExplicit = $false

function Show-Usage {
    Write-Host '停止云台书屋电子书采集台（以及它启动的本机合成服务）。'
    Write-Host ''
    Write-Host '用法：'
    Write-Host '  stop.bat                按 PID 文件、状态文件、端口和本项目进程查找并停止服务'
    Write-Host '  stop.bat --port 8123    同时检查指定书屋端口'
}

$RawArgs = @($args)
for ($i = 0; $i -lt $RawArgs.Count; $i++) {
    $arg = [string]$RawArgs[$i]
    if ($arg -eq '--port') {
        if ($i + 1 -ge $RawArgs.Count) {
            Write-Host '--port 需要参数。'
            exit 2
        }
        $i++
        $value = [string]$RawArgs[$i]
        $parsedPort = 0
        if ($value -notmatch '^\d+$' -or -not [int]::TryParse($value, [ref]$parsedPort) -or $parsedPort -lt 1 -or $parsedPort -gt 65535) {
            Write-Host '--port 必须是 1-65535 的整数。'
            exit 2
        }
        $Port = $parsedPort
        $PortExplicit = $true
    } elseif ($arg -match '^--port=(\d+)$') {
        $parsedPort = 0
        if (-not [int]::TryParse($Matches[1], [ref]$parsedPort) -or $parsedPort -lt 1 -or $parsedPort -gt 65535) {
            Write-Host '--port 必须是 1-65535 的整数。'
            exit 2
        }
        $Port = $parsedPort
        $PortExplicit = $true
    } elseif ($arg -in @('-h', '--help', '/?')) {
        Show-Usage
        exit 0
    } else {
        Write-Host "未知参数：$arg"
        Show-Usage
        exit 2
    }
}

$StatePid = $null
$StatePort = $null
$StateStartedAt = $null
if (Test-Path -LiteralPath $StateFile) {
    try {
        $state = Get-Content -LiteralPath $StateFile -Raw -ErrorAction Stop | ConvertFrom-Json
        if ([string]$state.pid -match '^\d+$') {
            $StatePid = [int]$state.pid
        }
        if ([string]$state.port -match '^\d+$') {
            $candidatePort = [int]$state.port
            if ($candidatePort -ge 1 -and $candidatePort -le 65535) {
                $StatePort = $candidatePort
            }
        }
        if ($state.started_at) {
            try {
                $StateStartedAt = [DateTimeOffset]::Parse([string]$state.started_at, [System.Globalization.CultureInfo]::InvariantCulture)
            } catch {
                $StateStartedAt = $null
            }
        }
    } catch {
        # 状态文件损坏时仍继续按端口和进程查找。
    }
}

if (-not $PortExplicit) {
    if ($env:EBOOK_PORT -match '^\d+$') {
        $envPort = 0
        if ([int]::TryParse([string]$env:EBOOK_PORT, [ref]$envPort) -and $envPort -ge 1 -and $envPort -le 65535) {
            $Port = $envPort
        }
    }
    if ($Port -eq 0 -and $null -ne $StatePort) {
        $Port = [int]$StatePort
    }
    if ($Port -eq 0) {
        $Port = 8111
    }
}

$Ports = New-Object 'System.Collections.Generic.List[int]'
[void]$Ports.Add($Port)
if ($null -ne $StatePort -and -not $Ports.Contains([int]$StatePort)) {
    [void]$Ports.Add([int]$StatePort)
}

$CanInspect = $true
$Processes = @()
try {
    $Processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
} catch {
    $CanInspect = $false
    Write-Warning "无法读取进程命令行，改用 PID、状态文件和端口查找：$($_.Exception.Message)"
}
$Fallback = -not $CanInspect
$ById = @{}
foreach ($proc in $Processes) {
    $ById[[int]$proc.ProcessId] = $proc
}

function Test-PythonName {
    param([string]$Name)
    return ($Name -match '^(python|pythonw|py)([0-9.]*)\.exe$')
}

function Get-ProcessExecutablePath {
    param([int]$ProcessId)
    if ($ById.ContainsKey($ProcessId)) {
        return [string]$ById[$ProcessId].ExecutablePath
    }
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return ''
    }
    try {
        return [string]$proc.Path
    } catch {
        return ''
    }
}

function Test-ProcessLooksLikeProjectPython {
    param([int]$ProcessId)
    $name = if ($ById.ContainsKey($ProcessId)) { [string]$ById[$ProcessId].Name } else {
        $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $proc) { '' } else { $proc.ProcessName + '.exe' }
    }
    if (-not (Test-PythonName -Name $name)) {
        return $false
    }
    $path = Get-ProcessExecutablePath -ProcessId $ProcessId
    $rootPrefix = $Root.TrimEnd('\') + '\'
    if ($path -and $path.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    # 虚拟环境 Python 的可执行文件可能解析到基础解释器；用 PID/状态文件与进程启动时间核对。
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) {
        return $false
    }
    try {
        $started = [DateTimeOffset]$proc.StartTime
    } catch {
        return $false
    }
    foreach ($file in @($PidFile, $StateFile)) {
        if (Test-Path -LiteralPath $file) {
            try {
                $stamp = [DateTimeOffset](Get-Item -LiteralPath $file -ErrorAction Stop).LastWriteTimeUtc
                if ([Math]::Abs(($started - $stamp).TotalSeconds) -le 10) {
                    return $true
                }
            } catch {
                # 忽略无法读取的计时信息。
            }
        }
    }
    if ($null -ne $StateStartedAt) {
        if ([Math]::Abs(($started - $StateStartedAt).TotalSeconds) -le 10) {
            return $true
        }
    }
    return $false
}

function Test-OwnedByProject {
    param([int]$ProcessId)
    $rootPrefix = $Root.TrimEnd('\') + '\'
    $current = $ById[$ProcessId]
    for ($depth = 0; $depth -lt 4; $depth++) {
        if ($null -eq $current) {
            break
        }
        $exe = [string]$current.ExecutablePath
        if ($exe -and $exe.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
        $cmd = [string]$current.CommandLine
        if ($cmd -and $cmd -match ("(?i)" + $RootPattern + "([\\/]|`"|'|\s|$)")) {
            return $true
        }
        $parentId = [int]$current.ParentProcessId
        if ($parentId -le 0) {
            break
        }
        $current = $ById[$parentId]
    }
    return $false
}

function Test-ProjectWebServer {
    param([int]$ProcessId)
    if ($Fallback) {
        return (Test-ProcessLooksLikeProjectPython -ProcessId $ProcessId)
    }
    $proc = $ById[$ProcessId]
    if ($null -eq $proc) {
        return $false
    }
    if (-not (Test-PythonName -Name ([string]$proc.Name))) {
        return $false
    }
    $cmd = [string]$proc.CommandLine
    if ($cmd -notmatch '(?i)(^|[\\/\s"''])app\.py(\s|"|$)') {
        return $false
    }
    return (Test-OwnedByProject -ProcessId $ProcessId)
}

function Test-ProjectTtsServer {
    param([int]$ProcessId)
    if ($Fallback) {
        return $false
    }
    $proc = $ById[$ProcessId]
    if ($null -eq $proc) {
        return $false
    }
    if (-not (Test-PythonName -Name ([string]$proc.Name))) {
        return $false
    }
    $cmd = [string]$proc.CommandLine
    if ($cmd -notmatch '(?i)(^|\s)-m\s+novel_tts(\s|$)') {
        return $false
    }
    if ($cmd -notmatch '(?i)(^|\s)serve(\s|$)') {
        return $false
    }
    return (Test-OwnedByProject -ProcessId $ProcessId)
}

function Stop-ServiceProcess {
    param([int]$ProcessId)
    # 浏览器可能由 app.py 启动，禁止递归终止子进程。
    $service = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $service -or -not (Test-PythonName -Name ($service.ProcessName + '.exe'))) {
        return
    }
    Stop-Process -InputObject $service -Force -ErrorAction SilentlyContinue
}

$Targets = New-Object 'System.Collections.Generic.HashSet[int]'
$WebTargets = New-Object 'System.Collections.Generic.HashSet[int]'
$TtsTargets = New-Object 'System.Collections.Generic.HashSet[int]'

function Add-Target {
    param([object]$Value)
    if ($null -eq $Value) {
        return
    }
    $text = ([string]$Value).Trim()
    if ($text -notmatch '^\d+$') {
        return
    }
    $candidate = 0
    if (-not [int]::TryParse($text, [ref]$candidate) -or $candidate -le 0) {
        return
    }
    if ($Targets.Contains($candidate)) {
        return
    }
    if (Test-ProjectWebServer -ProcessId $candidate) {
        [void]$Targets.Add($candidate)
        [void]$WebTargets.Add($candidate)
    } elseif (Test-ProjectTtsServer -ProcessId $candidate) {
        [void]$Targets.Add($candidate)
        [void]$TtsTargets.Add($candidate)
    }
}

$pidText = ''
if (Test-Path -LiteralPath $PidFile) {
    try {
        $pidText = (Get-Content -LiteralPath $PidFile -Raw -ErrorAction Stop).Trim()
    } catch {
        $pidText = ''
    }
}
Add-Target $pidText
Add-Target $StatePid

foreach ($listenPort in $Ports) {
    try {
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $listenPort -ErrorAction SilentlyContinue)
        foreach ($listener in $listeners) {
            Add-Target $listener.OwningProcess
        }
    } catch {
        # 旧系统可能没有 Get-NetTCPConnection，继续按进程查找。
    }
}

if ($CanInspect) {
    foreach ($proc in $Processes) {
        if (Test-PythonName -Name ([string]$proc.Name)) {
            Add-Target $proc.ProcessId
        }
    }
}

$TargetList = @($Targets | Sort-Object)
$WebList = @($WebTargets | Sort-Object)
$TtsList = @($TtsTargets | Sort-Object)

if ($TargetList.Count -eq 0) {
    $AliveRecorded = New-Object 'System.Collections.Generic.HashSet[int]'
    foreach ($recorded in @($pidText, $StatePid)) {
        $recordedPid = 0
        if ([int]::TryParse([string]$recorded, [ref]$recordedPid) -and $recordedPid -gt 0 -and (Get-Process -Id $recordedPid -ErrorAction SilentlyContinue)) {
            [void]$AliveRecorded.Add($recordedPid)
        }
    }
    if ($AliveRecorded.Count -gt 0) {
        Write-Host "PID 文件或状态文件里的进程 $(@($AliveRecorded | Sort-Object) -join '、') 不是本项目服务，未执行停止。"
        Write-Host "如确认要清理，请手动删除 $PidFile 和 $StateFile。"
        exit 1
    }
    Write-Host '没有发现正在运行的电子书采集台服务。'
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $StateFile -Force -ErrorAction SilentlyContinue
    exit 0
}

if ($TtsList.Count -gt 0) {
    Write-Host ('正在停止本机合成服务（PID {0}）...' -f ($TtsList -join '、'))
}
if ($WebList.Count -gt 0) {
    Write-Host ('正在停止书屋服务（PID {0}）...' -f ($WebList -join '、'))
}

foreach ($targetPid in $TtsList) {
    Stop-ServiceProcess -ProcessId $targetPid
}
foreach ($targetPid in $WebList) {
    Stop-ServiceProcess -ProcessId $targetPid
}

$deadline = (Get-Date).AddSeconds(5)
do {
    $remaining = @($TargetList | Where-Object {
        Get-Process -Id $_ -ErrorAction SilentlyContinue
    })
    if ($remaining.Count -eq 0) {
        break
    }
    Start-Sleep -Milliseconds 200
} while ((Get-Date) -lt $deadline)

if ($remaining.Count -gt 0) {
    foreach ($remainingPid in $remaining) {
        Stop-ServiceProcess -ProcessId $remainingPid
    }
    Start-Sleep -Seconds 1
    $remaining = @($TargetList | Where-Object {
        Get-Process -Id $_ -ErrorAction SilentlyContinue
    })
}

if ($remaining.Count -gt 0) {
    Write-Host ('无法停止进程：{0}' -f ($remaining -join '、'))
    Write-Host '请检查是否有权限结束这些进程，或手动结束它们。'
    exit 1
}

Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $StateFile -Force -ErrorAction SilentlyContinue
Write-Host '已停止。'
exit 0
