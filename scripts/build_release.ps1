<#
.SYNOPSIS
Reproducible Windows release build pipeline for JARVIS (PyInstaller sidecars + Vite + Tauri NSIS installer).
.PARAMETER CheckOnly
Validate prerequisites, specs, data assets, and Tauri release configuration without building binaries.
.PARAMETER DryRun
Alias for -CheckOnly.
.PARAMETER SidecarsOnly
Build and verify only the PyInstaller sidecars and build_meta.json stamp (used by GitHub Actions release.yml before tauri-action).
.PARAMETER Config
Optional explicit Tauri config JSON path to pass to `tauri build --config`.
.PARAMETER StopRunning
Stop running jarvis/jarvis-backend/jarvis-agent processes before cleaning build directories.
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$DryRun,
    [switch]$StopRunning,
    [switch]$SidecarsOnly,
    [string]$Config = ''
)

$ErrorActionPreference = 'Stop'
$IsCheck = $CheckOnly -or $DryRun
$Root = Split-Path -Parent $PSScriptRoot
$Failed = @()

function Pass([string]$Msg) { Write-Host "[OK]   $Msg" -ForegroundColor Green }
function Warn([string]$Msg) { Write-Host "[WARN] $Msg" -ForegroundColor Yellow }
function Fail([string]$Msg) { Write-Host "[FAIL] $Msg" -ForegroundColor Red; $script:Failed += $Msg }

# 1. Toolchain checks
$VenvPy = Join-Path $Root '.venv\Scripts\python.exe'
$Py = if (Test-Path $VenvPy) { $VenvPy } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
if ($Py) { Pass "Python: $Py ($(& $Py --version 2>&1))" } else { Fail "Python executable not found" }

foreach ($cmd in @('node', 'npm', 'cargo', 'rustc')) {
    $found = Get-Command $cmd -ErrorAction SilentlyContinue
    if ($found) { Pass "${cmd}: $($found.Source)" } else { Fail "$cmd not found in PATH" }
}

# 2. Required packaging files & assets
$RequiredPaths = @(
    'backend\build.spec',
    'backend\pyinstaller_entry.py',
    'backend\jarvis_backend\data\public_apis.json',
    'agent\build.spec',
    'agent\pyinstaller_entry.py',
    'src-tauri\tauri.conf.json',
    'src-tauri\tauri.release.conf.json'
)
foreach ($rel in $RequiredPaths) {
    $full = Join-Path $Root $rel
    if (Test-Path $full) { Pass "Asset/spec present: $rel" } else { Fail "Missing required file: $rel" }
}

# 3. Validate Tauri release config hygiene (no dev-mode.flag bundled!)
$BaseConfPath = Join-Path $Root 'src-tauri\tauri.conf.json'
$RelConfPath  = Join-Path $Root 'src-tauri\tauri.release.conf.json'
if (Test-Path $BaseConfPath) {
    $BaseConf = Get-Content $BaseConfPath -Raw | ConvertFrom-Json
    $ResJson = ($BaseConf.bundle.resources | ConvertTo-Json -Compress)
    if ($ResJson -match 'dev-mode\.flag') {
        Fail "src-tauri/tauri.conf.json still references dev-mode.flag in bundle.resources"
    } else {
        Pass "src-tauri/tauri.conf.json excludes dev-mode.flag"
    }
}
if (Test-Path $RelConfPath) {
    $RelConf = Get-Content $RelConfPath -Raw | ConvertFrom-Json
    $RelRes = $RelConf.bundle.resources
    if ($RelRes.'binaries/jarvis-backend' -eq 'jarvis-backend' -and $RelRes.'binaries/jarvis-agent' -eq 'jarvis-agent') {
        Pass "src-tauri/tauri.release.conf.json declares jarvis-backend & jarvis-agent sidecars"
    } else {
        Fail "src-tauri/tauri.release.conf.json missing sidecar resource mappings"
    }
}

# 4. PyInstaller availability
$HasPyInstaller = $false
if ($Py) {
    $piVer = & $Py -c "import importlib.util as u, importlib.metadata as m; print(m.version('pyinstaller')) if u.find_spec('PyInstaller') else exit(1)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $piVer) {
        $HasPyInstaller = $true
        Pass "PyInstaller: $piVer"
    } elseif ($IsCheck) {
        Warn "PyInstaller is not installed in $Py (run: $Py -m pip install pyinstaller before full release build)"
    } else {
        Fail "PyInstaller is required for full build (run: $Py -m pip install pyinstaller)"
    }
}

if ($Failed.Count -gt 0) {
    Write-Host "`nPreflight failed ($($Failed.Count) issue(s)):" -ForegroundColor Red
    $Failed | ForEach-Object { Write-Host " - $_" -ForegroundColor Red }
    exit 1
}

if ($IsCheck) {
    Write-Host "`nRelease build preflight passed cleanly (CheckOnly mode; no binaries built)." -ForegroundColor Cyan
    exit 0
}

# 5. Full release build
$Running = @(Get-Process -Name 'jarvis', 'jarvis-backend', 'jarvis-agent' -ErrorAction SilentlyContinue)
if ($Running.Count -gt 0) {
    if ($StopRunning) {
        Warn "Stopping $($Running.Count) running JARVIS process(es) before building..."
        $Running | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    } else {
        foreach ($proc in $Running) {
            $pPath = try { $proc.Path } catch { '' }
            if ($pPath -and ($pPath -like "$Root\src-tauri\binaries\*" -or $pPath -like "$Root\src-tauri\target\release\*")) {
                throw "Running build process '$($proc.Name)' (PID $($proc.Id)) locks $pPath. Close JARVIS or pass -StopRunning."
            }
            Warn "Running JARVIS process '$($proc.Name)' (PID $($proc.Id)) at '$pPath'. Close JARVIS from the system tray before installing the NSIS package."
        }
    }
}

$BuildSha = (& git -C $Root rev-parse --short HEAD 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $BuildSha) { $BuildSha = 'unknown' } else { $BuildSha = $BuildSha.Trim() }
$BuildTime = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
$env:JARVIS_BUILD_SHA = $BuildSha
$env:JARVIS_BUILD_TIME = $BuildTime

$AppVersion = '0.2.1'
if (Test-Path $BaseConfPath) {
    $ParsedConf = Get-Content $BaseConfPath -Raw | ConvertFrom-Json
    if ($ParsedConf.version) { $AppVersion = ([string]$ParsedConf.version).Trim() }
}
$MetaJson = @{ build_sha = $BuildSha; build_time = $BuildTime; version = $AppVersion } | ConvertTo-Json -Compress
$BackendMetaPath = Join-Path $Root 'backend\jarvis_backend\build_meta.json'
[System.IO.File]::WriteAllText($BackendMetaPath, $MetaJson, [System.Text.UTF8Encoding]::new($false))
if ($env:GITHUB_ENV) {
    Add-Content -Path $env:GITHUB_ENV -Value "JARVIS_BUILD_SHA=$BuildSha"
    Add-Content -Path $env:GITHUB_ENV -Value "JARVIS_BUILD_TIME=$BuildTime"
}
Pass "Stamped build metadata: version=$AppVersion sha=$BuildSha time=$BuildTime"

$BinRoot = Join-Path $Root 'src-tauri\binaries'
$CleanDirs = @(
    (Join-Path $Root 'dist'),
    (Join-Path $Root 'backend\build'),
    (Join-Path $Root 'agent\build'),
    $BinRoot,
    (Join-Path $Root 'src-tauri\target\release\jarvis-backend'),
    (Join-Path $Root 'src-tauri\target\release\jarvis-agent'),
    (Join-Path $Root 'src-tauri\target\release\bundle\nsis')
)
foreach ($dir in $CleanDirs) {
    if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
}
New-Item -ItemType Directory -Force -Path $BinRoot | Out-Null

Write-Host "`n=== Building jarvis-backend sidecar ===" -ForegroundColor Cyan
& $Py -m PyInstaller (Join-Path $Root 'backend\build.spec') `
    --distpath $BinRoot `
    --workpath (Join-Path $Root 'backend\build') `
    --noconfirm --clean
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed for backend" }

Write-Host "`n=== Building jarvis-agent sidecar ===" -ForegroundColor Cyan
& $Py -m PyInstaller (Join-Path $Root 'agent\build.spec') `
    --distpath $BinRoot `
    --workpath (Join-Path $Root 'agent\build') `
    --noconfirm --clean
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed for agent" }

foreach ($exe in @('jarvis-backend\jarvis-backend.exe', 'jarvis-agent\jarvis-agent.exe', 'jarvis-backend\_internal\jarvis_backend\build_meta.json')) {
    $target = Join-Path $BinRoot $exe
    if (-not (Test-Path $target)) { throw "Expected packaged artifact missing: $target" }
    Pass "Verified packaged artifact: $exe"
}

if ($SidecarsOnly) {
    Pass "Sidecar-only release preparation completed ($BuildSha @ $BuildTime)."
    exit 0
}

$TempUnsignedConfig = $null
Push-Location $Root
try {
    Write-Host "`n=== Building frontend bundle ===" -ForegroundColor Cyan
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }
    if (-not (Test-Path (Join-Path $Root 'dist\voice-worklet.js'))) {
        throw "dist/voice-worklet.js missing after npm run build"
    }
    Pass "Verified frontend asset: dist/voice-worklet.js"

    $BuildConf = $Config
    if (-not $BuildConf) {
        if (-not [string]::IsNullOrWhiteSpace($env:TAURI_SIGNING_PRIVATE_KEY)) {
            $BuildConf = Join-Path $Root 'src-tauri\tauri.release.conf.json'
            Pass "Signing key detected: building signed updater artifacts with $BuildConf"
        } else {
            # Local builds without TAURI_SIGNING_PRIVATE_KEY stay cleanly unsigned instead of failing on missing key.
            $RelObj = Get-Content (Join-Path $Root 'src-tauri\tauri.release.conf.json') -Raw | ConvertFrom-Json
            $RelObj.bundle.createUpdaterArtifacts = $false
            $TempUnsignedConfig = Join-Path ([System.IO.Path]::GetTempPath()) "jarvis-tauri-unsigned-$PID.json"
            [System.IO.File]::WriteAllText(
                $TempUnsignedConfig,
                ($RelObj | ConvertTo-Json -Depth 10 -Compress),
                [System.Text.UTF8Encoding]::new($false)
            )
            $BuildConf = $TempUnsignedConfig
            Warn "TAURI_SIGNING_PRIVATE_KEY not set: building unsigned local NSIS installer (no .sig/updater artifacts)."
        }
    }

    Write-Host "`n=== Building Tauri Windows installer ===" -ForegroundColor Cyan
    npx tauri build --config $BuildConf
    if ($LASTEXITCODE -ne 0) { throw "Tauri release build failed" }
} finally {
    if ($TempUnsignedConfig -and (Test-Path $TempUnsignedConfig)) {
        Remove-Item -Force $TempUnsignedConfig -ErrorAction SilentlyContinue
    }
    Pop-Location
}

Pass "Release build completed ($BuildSha @ $BuildTime). Check src-tauri/target/release/bundle/nsis/ for installer output."
