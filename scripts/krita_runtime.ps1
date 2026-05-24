param(
    [ValidateSet("check", "deploy", "restore", "smoke", "launch")]
    [string]$Action = "check",

    [string]$SourceRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$PykritaRoot = (Join-Path $env:APPDATA "krita\pykrita"),
    [string]$BackupPath = "",
    [string]$BaseUrl = "http://127.0.0.1:8900",
    [string]$KritaExe = "C:\Program Files\Krita (x64)\bin\krita.exe",
    [string]$OpenFile = "",
    [switch]$NoNewImage,
    [switch]$ForceDeploy,
    [switch]$PiApi,
    [int]$NewImageWidth = 512,
    [int]$NewImageHeight = 512,
    [int]$TimeoutSec = 5
)

$ErrorActionPreference = "Stop"

$PluginName = "ai_diffusion"
$DeployTarget = Join-Path $PykritaRoot $PluginName
$AllowList = @(
    "ai_diffusion\pi_api.py",
    "ai_diffusion\extension.py",
    "ai_diffusion\settings.py",
    "ai_diffusion\ui\diffusion.py"
)

function Write-Step($Message) {
    Write-Output "[krita-runtime] $Message"
}

function Assert-InsideDirectory($Path, $ExpectedParent) {
    $resolvedPath = [System.IO.Path]::GetFullPath($Path)
    $resolvedParent = [System.IO.Path]::GetFullPath($ExpectedParent)
    if (-not $resolvedPath.StartsWith($resolvedParent, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Path is outside expected directory: $resolvedPath"
    }
}

function Assert-KritaClosed {
    $krita = Get-Process | Where-Object { $_.ProcessName -like "*krita*" }
    if ($krita) {
        $ids = ($krita | ForEach-Object { "$($_.ProcessName):$($_.Id)" }) -join ", "
        throw "Krita is running. Close Krita before deploy/restore. Processes: $ids"
    }
}

function Assert-DeployTarget {
    if (-not (Test-Path -LiteralPath $PykritaRoot)) {
        throw "pykrita root does not exist: $PykritaRoot"
    }
    if (-not (Test-Path -LiteralPath $DeployTarget)) {
        throw "Krita deploy target does not exist: $DeployTarget"
    }

    $targetItem = Get-Item -LiteralPath $DeployTarget -Force
    if ($targetItem.LinkType) {
        throw "Deploy target must be a real directory, not $($targetItem.LinkType): $DeployTarget"
    }
}

function Test-PythonSyntax($Files) {
    $python = Get-Command python -ErrorAction Stop
    & $python.Source -m py_compile @Files
}

function Invoke-Check {
    Write-Step "source: $SourceRoot"
    Write-Step "target: $DeployTarget"
    Assert-DeployTarget

    foreach ($relative in $AllowList) {
        $source = Join-Path $SourceRoot $relative
        $target = Join-Path $PykritaRoot $relative
        if (-not (Test-Path -LiteralPath $source)) {
            throw "missing source: $source"
        }
        if (-not (Test-Path -LiteralPath $target)) {
            Write-Step "missing deployed file: $target"
            continue
        }
        $sourceHash = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
        $targetHash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
        $status = if ($sourceHash -eq $targetHash) { "match" } else { "diff" }
        Write-Step "$status $relative"
    }
}

function Test-AllowListMatches {
    foreach ($relative in $AllowList) {
        $source = Join-Path $SourceRoot $relative
        $target = Join-Path $PykritaRoot $relative
        if (-not (Test-Path -LiteralPath $source)) {
            throw "missing source: $source"
        }
        if (-not (Test-Path -LiteralPath $target)) {
            return $false
        }
        $sourceHash = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
        $targetHash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
        if ($sourceHash -ne $targetHash) {
            return $false
        }
    }
    return $true
}

function Invoke-Deploy {
    Assert-KritaClosed
    Assert-DeployTarget
    Assert-InsideDirectory $DeployTarget $PykritaRoot

    if ((Test-AllowListMatches) -and -not $ForceDeploy) {
        Write-Step "deploy skipped: allowlist already matches target"
        Write-Step "use -ForceDeploy to create a fresh backup and copy anyway"
        return
    }

    $timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $backup = Join-Path $PykritaRoot "ai_diffusion.before_pi_api_v150_$timestamp"
    Write-Step "backup: $backup"
    Copy-Item -LiteralPath $DeployTarget -Destination $backup -Recurse

    $deployedFiles = @()
    foreach ($relative in $AllowList) {
        $source = Join-Path $SourceRoot $relative
        $target = Join-Path $PykritaRoot $relative
        if (-not (Test-Path -LiteralPath $source)) {
            throw "missing source: $source"
        }
        $targetParent = Split-Path -Parent $target
        New-Item -ItemType Directory -Force -Path $targetParent | Out-Null
        Copy-Item -LiteralPath $source -Destination $target -Force
        $deployedFiles += $target
        Write-Step "deployed: $relative"
    }

    Test-PythonSyntax $deployedFiles
    Write-Step "syntax check: ok"
}

function Invoke-Restore {
    Assert-KritaClosed
    if ([string]::IsNullOrWhiteSpace($BackupPath)) {
        throw "Restore requires -BackupPath"
    }
    if (-not (Test-Path -LiteralPath $BackupPath)) {
        throw "backup does not exist: $BackupPath"
    }
    Assert-InsideDirectory $DeployTarget $PykritaRoot
    Assert-InsideDirectory $BackupPath $PykritaRoot

    if (Test-Path -LiteralPath $DeployTarget) {
        $targetItem = Get-Item -LiteralPath $DeployTarget -Force
        if ($targetItem.LinkType) {
            throw "Refusing to remove linked deploy target: $DeployTarget"
        }
        Remove-Item -LiteralPath $DeployTarget -Recurse -Force
    }
    Copy-Item -LiteralPath $BackupPath -Destination $DeployTarget -Recurse
    Write-Step "restored from: $BackupPath"
}

function Invoke-Smoke {
    $routes = @("/api/status", "/api/styles", "/api/jobs")
    foreach ($route in $routes) {
        $url = "$BaseUrl$route"
        try {
            $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec $TimeoutSec
            Write-Step "ok $route http=$($response.StatusCode)"
        } catch {
            throw "smoke failed for $route at $url`: $($_.Exception.Message)"
        }
    }
}

function Invoke-Launch {
    if (-not (Test-Path -LiteralPath $KritaExe)) {
        throw "Krita executable does not exist: $KritaExe"
    }
    $krita = Get-Process | Where-Object { $_.ProcessName -like "*krita*" }
    if ($krita) {
        $ids = ($krita | ForEach-Object { "$($_.ProcessName):$($_.Id)" }) -join ", "
        Write-Step "Krita already running: $ids"
        return
    }

    $arguments = @("--nosplash")
    if (-not [string]::IsNullOrWhiteSpace($OpenFile)) {
        if (-not (Test-Path -LiteralPath $OpenFile)) {
            throw "OpenFile does not exist: $OpenFile"
        }
        $arguments += $OpenFile
    } elseif (-not $NoNewImage) {
        $arguments += @("--new-image", "RGBA,U8,$NewImageWidth,$NewImageHeight")
    }

    if ($PiApi) {
        $env:KRITA_AI_PI_API = "1"
        Write-Step "pi API enabled via env KRITA_AI_PI_API=1"
    } else {
        Remove-Item Env:\KRITA_AI_PI_API -ErrorAction SilentlyContinue
        Write-Step "pi API closed (no -PiApi switch)"
    }

    Start-Process -FilePath $KritaExe -ArgumentList $arguments
    Write-Step "launched: $KritaExe $($arguments -join ' ')"
}

switch ($Action) {
    "check" { Invoke-Check }
    "deploy" { Invoke-Deploy }
    "restore" { Invoke-Restore }
    "smoke" { Invoke-Smoke }
    "launch" { Invoke-Launch }
}
