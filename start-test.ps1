$ErrorActionPreference = 'Stop'

$repoRoot = $PSScriptRoot
$frontendRoot = Join-Path $repoRoot 'frontend'
$projectCacheRoot = Join-Path $env:LOCALAPPDATA 'MalodyVMetrics'
$frontendDist = Join-Path $projectCacheRoot 'frontend-dist'
$distIndex = Join-Path $frontendDist 'index.html'
$dependencyDirectory = Join-Path $projectCacheRoot 'node_modules'
$frontendNodeModules = Join-Path $frontendRoot 'node_modules'
$pythonCacheDirectory = Join-Path $projectCacheRoot 'python-cache'
$viteCacheDirectory = Join-Path $projectCacheRoot 'cache\vite'
$npmCacheDirectory = Join-Path $projectCacheRoot 'npm-cache'
$testRunsDirectory = Join-Path $projectCacheRoot 'test-runs'
$temporaryDirectory = Join-Path $projectCacheRoot 'temp'

$previousMetricsData = $env:MALODY_METRICS_DATA
$previousReworkRoot = $env:MALODY_REWORK_ROOT
$previousBakaRoot = $env:MALODY_BAKA_TOOLKIT_ROOT
$previousPythonCache = $env:PYTHONPYCACHEPREFIX
$previousFrontendDist = $env:MVM_FRONTEND_DIST
$previousViteCache = $env:MVM_VITE_CACHE_DIR
$previousNpmCache = $env:npm_config_cache
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
$previousTmpDir = $env:TMPDIR

$testData = Join-Path $testRunsDirectory (
    'MalodyVMetrics-test-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') +
    '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
)
$defaultReworkRoot = Join-Path $repoRoot 'vendor\nonebot_plugin_rework'
$defaultBakaRoot = Join-Path $repoRoot 'vendor\nonebot_plugin_osumania_toolkit'
$stdoutLog = Join-Path $testData 'backend.stdout.log'
$stderrLog = Join-Path $testData 'backend.stderr.log'
$backend = $null

try {
    foreach ($directory in @($frontendDist, $dependencyDirectory, $pythonCacheDirectory, $viteCacheDirectory, $npmCacheDirectory, $testRunsDirectory, $temporaryDirectory)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    New-Item -ItemType Directory -Path $testData -Force | Out-Null

    $env:MALODY_METRICS_DATA = $testData
    $env:PYTHONPYCACHEPREFIX = $pythonCacheDirectory
    $env:MVM_FRONTEND_DIST = $frontendDist
    $env:MVM_VITE_CACHE_DIR = $viteCacheDirectory
    $env:npm_config_cache = $npmCacheDirectory
    $env:TEMP = $temporaryDirectory
    $env:TMP = $temporaryDirectory
    $env:TMPDIR = $temporaryDirectory
    if (!$env:MALODY_REWORK_ROOT -and (Test-Path $defaultReworkRoot)) {
        $env:MALODY_REWORK_ROOT = $defaultReworkRoot
    }
    if (!$env:MALODY_BAKA_TOOLKIT_ROOT -and (Test-Path $defaultBakaRoot)) {
        $env:MALODY_BAKA_TOOLKIT_ROOT = $defaultBakaRoot
    }

    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
    $npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue

    if (!$pythonCommand) {
        throw '找不到 Python。请先安装 Python 3.11 或更新版本，并确保 python 已加入 PATH。'
    }
    if (!$nodeCommand -or !$npmCommand) {
        throw '找不到 Node.js 或 npm。请先安装 Node.js 20 或更新版本，并确保 node、npm 已加入 PATH。'
    }

    $nodeVersionText = & $nodeCommand.Source --version
    if ($nodeVersionText -notmatch '^v?(?<major>\d+)') {
        throw '无法识别 Node.js 版本。请安装 Node.js 20 或更新版本。'
    }
    if ([int]$Matches.major -lt 20) {
        throw "当前 Node.js 版本为 $nodeVersionText；本项目需要 20 或更新版本。"
    }

    $portProbe = [System.Net.Sockets.TcpListener]::new(
        [System.Net.IPAddress]::Loopback,
        8000
    )
    try {
        $portProbe.Start()
    }
    catch {
        throw '127.0.0.1:8000 已被占用。请先停止已有实例，再运行测试脚本。'
    }
    finally {
        $portProbe.Stop()
    }

    & $pythonCommand.Source -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'
    if ($LASTEXITCODE -ne 0) {
        throw '本项目需要 Python 3.11 或更新版本。'
    }

    & $pythonCommand.Source -c 'import fastapi, uvicorn'
    if ($LASTEXITCODE -ne 0) {
        throw 'Python 后端依赖尚未安装。请先运行：python -m pip install -r backend/requirements.txt'
    }

    if (!(Test-Path $frontendNodeModules)) {
        New-Item -ItemType Junction -Path $frontendNodeModules -Target $dependencyDirectory | Out-Null
    } else {
        $dependencyItem = Get-Item -LiteralPath $frontendNodeModules -Force
        if ($dependencyItem.LinkType -ne 'Junction') {
            throw "前端依赖位置不是目录联接：$frontendNodeModules"
        }
        $currentTarget = [string]($dependencyItem.Target -join '')
        if ([System.IO.Path]::GetFullPath($currentTarget) -ne [System.IO.Path]::GetFullPath($dependencyDirectory)) {
            throw "前端依赖联接未指向项目缓存目录：$currentTarget"
        }
    }

    if (!(Test-Path (Join-Path $frontendNodeModules 'vite'))) {
        Push-Location $frontendRoot
        try {
            & $npmCommand.Source ci
            if ($LASTEXITCODE -ne 0) {
                throw '前端依赖安装失败。'
            }
        }
        finally {
            Pop-Location
        }
    }

    $buildInputs = @(
        Get-ChildItem (Join-Path $frontendRoot 'src') -Recurse -File
        Get-ChildItem $frontendRoot -File
    )
    $latestSource = $buildInputs |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    $needsBuild = !(Test-Path $distIndex)

    if (!$needsBuild) {
        $needsBuild = $latestSource.LastWriteTimeUtc -gt (Get-Item $distIndex).LastWriteTimeUtc
    }

    if ($needsBuild) {
        Push-Location $frontendRoot
        try {
            & $npmCommand.Source run build
            if ($LASTEXITCODE -ne 0) {
                throw '前端构建失败。'
            }
        }
        finally {
            Pop-Location
        }
    }

    $backend = Start-Process `
        -FilePath $pythonCommand.Source `
        -ArgumentList @('-m', 'backend.app') `
        -WorkingDirectory $repoRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru

    $ready = $false
    for ($attempt = 0; $attempt -lt 45; $attempt++) {
        if ($backend.HasExited) {
            break
        }

        try {
            Invoke-WebRequest `
                -Uri 'http://127.0.0.1:8000/api/health' `
                -UseBasicParsing `
                -TimeoutSec 2 | Out-Null
            $ready = $true
            break
        }
        catch {
            Start-Sleep -Seconds 1
        }
    }

    if (!$ready) {
        if (Test-Path $stderrLog) {
            Get-Content $stderrLog -Tail 30
        }
        if (Test-Path $stdoutLog) {
            Get-Content $stdoutLog -Tail 30
        }
        throw "后端未能启动。查看日志：$stderrLog"
    }

    Start-Process 'http://127.0.0.1:8000'
    Write-Host '测试面板：http://127.0.0.1:8000'
    Write-Host "临时数据库与日志：$testData"
    Write-Host '按 Enter 停止本次测试服务；临时数据目录会保留。'
    Read-Host | Out-Null
}
finally {
    if ($backend -and !$backend.HasExited) {
        $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
        & $taskkill /PID $backend.Id /T /F 2>$null | Out-Null
    }

    $env:MALODY_METRICS_DATA = $previousMetricsData
    $env:MALODY_REWORK_ROOT = $previousReworkRoot
    $env:MALODY_BAKA_TOOLKIT_ROOT = $previousBakaRoot
    $env:PYTHONPYCACHEPREFIX = $previousPythonCache
    $env:MVM_FRONTEND_DIST = $previousFrontendDist
    $env:MVM_VITE_CACHE_DIR = $previousViteCache
    $env:npm_config_cache = $previousNpmCache
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
    $env:TMPDIR = $previousTmpDir
}
