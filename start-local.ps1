param(
    [switch]$NoBrowser,
    [switch]$StopOnly
)

$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$projectCacheRoot = Join-Path $env:LOCALAPPDATA 'MalodyVMetrics'
$runtimeDirectory = Join-Path $projectCacheRoot 'runtime'
$frontendDistDirectory = Join-Path $projectCacheRoot 'frontend-dist'
$pythonCacheDirectory = Join-Path $projectCacheRoot 'python-cache'
$viteCacheDirectory = Join-Path $projectCacheRoot 'cache\vite'
$npmCacheDirectory = Join-Path $projectCacheRoot 'npm-cache'
$temporaryDirectory = Join-Path $projectCacheRoot 'temp'
$frontendDirectory = Join-Path $projectRoot 'frontend'
$frontendNodeModules = Join-Path $frontendDirectory 'node_modules'
$dependencyDirectory = Join-Path $projectCacheRoot 'node_modules'
$persistentDataDirectory = Join-Path $projectCacheRoot 'data'

if (-not ('MalodyMetricsConsoleControl' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class MalodyMetricsConsoleControl {
    [DllImport("kernel32.dll", SetLastError = true)] public static extern bool FreeConsole();
    [DllImport("kernel32.dll", SetLastError = true)] public static extern bool AttachConsole(uint processId);
    [DllImport("kernel32.dll", SetLastError = true)] public static extern uint GetConsoleProcessList(uint[] processList, uint processCount);
    [DllImport("kernel32.dll", SetLastError = true)] public static extern bool SetConsoleCtrlHandler(IntPtr handler, bool add);
    [DllImport("kernel32.dll", SetLastError = true)] public static extern bool GenerateConsoleCtrlEvent(uint ctrlEvent, uint processGroupId);
}
'@
}

function Stop-BackendGracefully([int]$processId) {
    [MalodyMetricsConsoleControl]::FreeConsole() | Out-Null
    if (-not [MalodyMetricsConsoleControl]::AttachConsole([uint32]$processId)) {
        throw "无法附加到后端控制台；为避免损坏正在运行的任务，不会强制结束 PID $processId。"
    }

    $ignoreCtrlC = $false
    try {
        $consoleProcesses = New-Object uint32[] 64
        $processCount = [MalodyMetricsConsoleControl]::GetConsoleProcessList($consoleProcesses, 64)
        if ($processCount -gt $consoleProcesses.Length) {
            throw '后端控制台进程过多；为避免影响其他进程，不会发送关停信号。'
        }
        $attachedIds = @($consoleProcesses[0..([Math]::Max(0, [int]$processCount - 1))])
        $unexpectedIds = @($attachedIds | Where-Object { $_ -ne $PID -and $_ -ne $processId })
        if ($attachedIds -notcontains [uint32]$processId -or $unexpectedIds.Count -gt 0) {
            throw '后端控制台还附着其他进程；为避免中断它们，不会发送关停信号。'
        }
        if (-not [MalodyMetricsConsoleControl]::SetConsoleCtrlHandler([IntPtr]::Zero, $true)) {
            throw '无法保护启动脚本自身免受后端 Ctrl+C 信号影响。'
        }
        $ignoreCtrlC = $true
        if (-not [MalodyMetricsConsoleControl]::GenerateConsoleCtrlEvent(0, 0)) {
            throw "向后端发送正常关停信号失败：$([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
        }
    } finally {
        [MalodyMetricsConsoleControl]::FreeConsole() | Out-Null
        if ($ignoreCtrlC) {
            [MalodyMetricsConsoleControl]::SetConsoleCtrlHandler([IntPtr]::Zero, $false) | Out-Null
        }
    }

    Write-Output "等待后端 PID $processId 完成当前任务并关闭 SQLite…"
    try {
        Wait-Process -Id $processId -ErrorAction Stop
    } catch {
        if (Get-Process -Id $processId -ErrorAction SilentlyContinue) {
            throw
        }
    }
}

foreach ($port in @(5174, 8010)) {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
        $serviceProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)"
        $commandLine = [string]$serviceProcess.CommandLine
        $isMetricsBackend = $port -eq 8010 -and $commandLine -match 'uvicorn\s+backend\.app\.main:app'
        $isMetricsFrontend = $port -eq 5174 -and $commandLine -match 'vite' -and $commandLine.Contains($frontendDirectory)
        if (!$isMetricsBackend -and !$isMetricsFrontend) {
            throw "端口 $port 已由其他程序使用，未停止该程序。"
        }
        if ($port -eq 8010) {
            Stop-BackendGracefully -processId $listener.OwningProcess
        } else {
            Stop-Process -Id $listener.OwningProcess -Force
        }
    }
}

if ($StopOnly) {
    Write-Output 'MalodyVMetrics 后端与前端已停止。'
    return
}

$previousProxy = $env:MVM_API_PROXY_TARGET
$previousFrontendDist = $env:MVM_FRONTEND_DIST
$previousPythonCache = $env:PYTHONPYCACHEPREFIX
$previousOpenBlasThreads = $env:OPENBLAS_NUM_THREADS
$previousTrustFileContent = $env:MALODY_METRICS_TRUST_FILE_CONTENT
$previousViteCache = $env:MVM_VITE_CACHE_DIR
$previousNpmCache = $env:npm_config_cache
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
$previousTmpDir = $env:TMPDIR
try {
    foreach ($directory in @($runtimeDirectory, $frontendDistDirectory, $pythonCacheDirectory, $viteCacheDirectory, $npmCacheDirectory, $temporaryDirectory)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    New-Item -ItemType Directory -Path $persistentDataDirectory -Force | Out-Null
    if (Test-Path -LiteralPath $frontendNodeModules) {
        $dependencyItem = Get-Item -LiteralPath $frontendNodeModules -Force
        if ($dependencyItem.LinkType -ne 'Junction') {
            throw "前端依赖位置不是目录联接：$frontendNodeModules"
        }
        $currentTarget = [string]($dependencyItem.Target -join '')
        if ([System.IO.Path]::GetFullPath($currentTarget) -ne [System.IO.Path]::GetFullPath($dependencyDirectory)) {
            throw "前端依赖联接未指向项目缓存目录：$currentTarget"
        }
    } else {
        New-Item -ItemType Junction -Path $frontendNodeModules -Target $dependencyDirectory | Out-Null
    }
    [Environment]::SetEnvironmentVariable('MALODY_METRICS_DATA', $persistentDataDirectory, 'User')
    $env:MALODY_METRICS_DATA = $persistentDataDirectory
    $env:MVM_API_PROXY_TARGET = 'http://127.0.0.1:8010'
    $env:MVM_FRONTEND_DIST = $frontendDistDirectory
    $env:PYTHONPYCACHEPREFIX = $pythonCacheDirectory
    $env:OPENBLAS_NUM_THREADS = '1'
    $env:MALODY_METRICS_TRUST_FILE_CONTENT = '1'
    $env:MVM_VITE_CACHE_DIR = $viteCacheDirectory
    $env:npm_config_cache = $npmCacheDirectory
    $env:TEMP = $temporaryDirectory
    $env:TMP = $temporaryDirectory
    $env:TMPDIR = $temporaryDirectory
    $backendProcess = Start-Process -FilePath (Get-Command python).Source `
        -ArgumentList @('-m', 'uvicorn', 'backend.app.main:app', '--host', '127.0.0.1', '--port', '8010') `
        -WorkingDirectory $projectRoot -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $runtimeDirectory 'backend.stdout.log') `
        -RedirectStandardError (Join-Path $runtimeDirectory 'backend.stderr.log') -PassThru
    $frontendProcess = Start-Process -FilePath $env:ComSpec `
        -ArgumentList @('/d', '/c', 'npm.cmd run dev -- --host 127.0.0.1 --port 5174') `
        -WorkingDirectory $frontendDirectory -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $runtimeDirectory 'frontend.stdout.log') `
        -RedirectStandardError (Join-Path $runtimeDirectory 'frontend.stderr.log') -PassThru
    Write-Output "前端 http://127.0.0.1:5174"
    Write-Output "后端 http://127.0.0.1:8010"
    Write-Output "数据 $env:MALODY_METRICS_DATA"
    Write-Output "已启动后端进程 $($backendProcess.Id)，前端启动进程 $($frontendProcess.Id)"
    if (!$NoBrowser) {
        Start-Sleep -Seconds 2
        Start-Process 'http://127.0.0.1:5174'
    }
} finally {
    $env:MVM_API_PROXY_TARGET = $previousProxy
    $env:MVM_FRONTEND_DIST = $previousFrontendDist
    $env:PYTHONPYCACHEPREFIX = $previousPythonCache
    $env:OPENBLAS_NUM_THREADS = $previousOpenBlasThreads
    $env:MALODY_METRICS_TRUST_FILE_CONTENT = $previousTrustFileContent
    $env:MVM_VITE_CACHE_DIR = $previousViteCache
    $env:npm_config_cache = $previousNpmCache
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
    $env:TMPDIR = $previousTmpDir
}
