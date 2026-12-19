param()

$ErrorActionPreference = 'Stop'
$Root = [System.IO.Path]::GetFullPath((Split-Path -Parent $MyInvocation.MyCommand.Path))
$Root = $Root.TrimEnd('\')
$PidFile = Join-Path $Root 'run\server.pid'
$StateFile = Join-Path $Root 'run\server.json'
$Port = 0
$PortExplicit = $false

function Show-Usage {
    Write-Host '停止云台书屋电子书采集台。'
    Write-Host ''
    Write-Host '用法：'
    Write-Host '  stop.bat                按 PID 文件、状态文件、8111 端口和本项目 app.py 进程查找服务'
    Write-Host '  stop.bat --port 8123    同时检查指定端口'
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
        if ($value -notmatch '^\d+$') {
            Write-Host '--port 必须是整数。'
            exit 2
        }
        $Port = [int]$value
        $PortExplicit = $true
    } elseif ($arg -match '^--port=(\d+)$') {
        $Port = [int]$Matches[1]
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
if (Test-Path -LiteralPath $StateFile) {
    try {
        $state = Get-Content -LiteralPath $StateFile -Raw -ErrorAction Stop | ConvertFrom-Json
        if ([string]$state.pid -match '^\d+$') {
            $StatePid = [int]$state.pid
        }
        if ([string]$state.port -match '^\d+$') {
            $StatePort = [int]$state.port
        }
    } catch {
        # 状态文件损坏时仍继续按端口和进程查找。
    }
}

if (-not $PortExplicit) {
    if ($env:EBOOK_PORT -match '^\d+$') {
        $Port = [int]$env:EBOOK_PORT
    } elseif ($null -ne $StatePort) {
        $Port = [int]$StatePort
    } else {
        $Port = 8111
    }
}

$Ports = New-Object 'System.Collections.Generic.List[int]'
[void]$Ports.Add($Port)
if ($null -ne $StatePort -and -not $Ports.Contains([int]$StatePort)) {
    [void]$Ports.Add([int]$StatePort)
}

$Processes = @(Get-CimInstance Win32_Process)
$ById = @{}
foreach ($proc in $Processes) {
    $ById[[int]$proc.ProcessId] = $proc
}

function Test-ProjectServer {
    param([int]$ProcessId)
    $proc = $ById[$ProcessId]
    if ($null -eq $proc) {
        return $false
    }
    if ([string]$proc.Name -notmatch '^(python|pythonw|py)([0-9.]*)\.exe$') {
        return $false
    }
    $cmd = [string]$proc.CommandLine
    if ($cmd -notmatch '(?i)(^|[\\/\s"''])app\.py(\s|"|$)') {
        return $false
    }
    $rootPrefix = $Root.TrimEnd('\') + '\'
    if ($cmd.IndexOf($Root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
        return $true
    }
    if ($proc.ExecutablePath -and ([string]$proc.ExecutablePath).StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    $parent = $ById[[int]$proc.ParentProcessId]
    if ($null -ne $parent) {
        if ($parent.ExecutablePath -and ([string]$parent.ExecutablePath).StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
        if ([string]$parent.CommandLine -and ([string]$parent.CommandLine).IndexOf($Root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            return $true
        }
    }
    return $false
}

$Targets = New-Object 'System.Collections.Generic.HashSet[int]'

function Add-Target {
    param([object]$Value)
    if ($null -eq $Value) {
        return
    }
    $text = ([string]$Value).Trim()
    if ($text -notmatch '^\d+$') {
        return
    }
    $candidate = [int]$text
    if (-not $Targets.Contains($candidate) -and (Test-ProjectServer -ProcessId $candidate)) {
        [void]$Targets.Add($candidate)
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

foreach ($proc in $Processes) {
    if ([string]$proc.Name -match '^(python|pythonw|py)([0-9.]*)\.exe$') {
        Add-Target $proc.ProcessId
    }
}

$TargetList = @($Targets | Sort-Object)

if ($TargetList.Count -eq 0) {
    $pidAlive = $false
    if ($pidText -match '^\d+$') {
        $pidAlive = [bool](Get-Process -Id ([int]$pidText) -ErrorAction SilentlyContinue)
    }
    if ($pidAlive) {
        Write-Host "PID 文件里的进程 $pidText 不是本项目服务，未执行停止。"
        Write-Host "如确认要清理，请手动删除 $PidFile。"
        exit 1
    }
    Write-Host '没有发现正在运行的电子书采集台服务。'
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $StateFile -Force -ErrorAction SilentlyContinue
    exit 0
}

Write-Host ('正在停止电子书采集台（PID {0}）...' -f ($TargetList -join '、'))
foreach ($targetPid in $TargetList) {
    Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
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
        & taskkill.exe /PID $remainingPid /T /F *> $null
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
