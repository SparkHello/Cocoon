[CmdletBinding()]
param(
    [switch]$SkipToolInstall,
    [switch]$SkipTailscale,
    [switch]$SkipFrontend,
    [switch]$ValidateOnly
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Venv = Join-Path $Root ".venv"
$VenvPython = Join-Path $Venv "Scripts\python.exe"

function Refresh-ProcessPath {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $existing = $env:Path
    $env:Path = "$machine;$user;$existing"
}

function Test-Tool {
    param([Parameter(Mandatory = $true)][string]$Name)
    try {
        & $Name --version *> $null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Install-WingetPackage {
    param(
        [Parameter(Mandatory = $true)][string]$Id,
        [Parameter(Mandatory = $true)][string]$Label
    )
    if (-not (Test-Tool "winget")) {
        throw "winget is required to install $Label. Install App Installer, then rerun setup."
    }
    Write-Host "Installing $Label..."
    & winget install --id $Id --exact --source winget --accept-package-agreements --accept-source-agreements --silent
    if ($LASTEXITCODE -ne 0) {
        throw "winget could not install $Label (exit $LASTEXITCODE)."
    }
    Refresh-ProcessPath
}

function Update-WingetPackage {
    param(
        [Parameter(Mandatory = $true)][string]$Id,
        [Parameter(Mandatory = $true)][string]$Label
    )
    if (-not (Test-Tool "winget")) {
        throw "winget is required to update $Label. Install App Installer, then rerun setup."
    }
    Write-Host "Updating $Label..."
    & winget upgrade --id $Id --exact --source winget --accept-package-agreements --accept-source-agreements --silent
    Refresh-ProcessPath
}

function Test-CompatibleNode {
    if (-not (Test-Tool "node")) { return $false }
    try {
        $raw = (& node -p "process.versions.node").Trim()
        $parts = $raw.Split('.')
        $major = [int]$parts[0]
        $minor = [int]$parts[1]
        return ($major -gt 22) -or ($major -eq 22 -and $minor -ge 12)
    } catch {
        return $false
    }
}

function Test-CompatiblePnpm {
    if (-not (Test-Tool "pnpm")) { return $false }
    try {
        $version = [version]((& pnpm --version).Trim())
        return $version -eq [version]"10.13.1"
    } catch {
        return $false
    }
}

function Resolve-Python {
    $candidates = @(
        @{ Command = "py"; Prefix = @("-3.12") },
        @{ Command = "python"; Prefix = @() },
        @{ Command = "python3"; Prefix = @() }
    )
    foreach ($candidate in $candidates) {
        try {
            $command = $candidate.Command
            $prefix = @($candidate.Prefix)
            & $command @prefix -c "import sys; assert sys.version_info >= (3, 12); print(sys.executable)" *> $null
            if ($LASTEXITCODE -eq 0) {
                return [PSCustomObject]@{ Command = $command; Prefix = $prefix }
            }
        } catch {
            continue
        }
    }
    return $null
}

$Python = $null
if (Test-Path -LiteralPath $VenvPython) {
    & $VenvPython -c "import sys; assert (3, 12) <= sys.version_info[:2] < (3, 13)" *> $null
    if ($LASTEXITCODE -ne 0) {
        throw "The existing .venv does not use the locked Python 3.12 runtime. Remove or replace it explicitly."
    }
} else {
    $Python = Resolve-Python
    if ($null -eq $Python -and -not $SkipToolInstall) {
        Install-WingetPackage -Id "Python.Python.3.12" -Label "Python 3.12"
        $Python = Resolve-Python
    }
    if ($null -eq $Python) {
        throw "Python 3.12.x was not found. Install it or rerun without -SkipToolInstall."
    }
    $PythonCommand = $Python.Command
    $PythonPrefix = @($Python.Prefix)
    & $PythonCommand @PythonPrefix -m venv $Venv
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the Python virtual environment."
    }
}

if (-not $SkipTailscale -and -not (Test-Tool "tailscale") -and -not $SkipToolInstall) {
    Install-WingetPackage -Id "Tailscale.Tailscale" -Label "Tailscale"
}
if (-not $SkipTailscale -and -not (Test-Tool "tailscale")) {
    Write-Warning "Tailscale was not found. The app remains safely available on this PC only."
}

if (-not $SkipFrontend) {
    if (-not (Test-CompatibleNode) -and -not $SkipToolInstall) {
        if (Test-Tool "node") {
            Update-WingetPackage -Id "OpenJS.NodeJS.LTS" -Label "Node.js LTS"
        } else {
            Install-WingetPackage -Id "OpenJS.NodeJS.LTS" -Label "Node.js LTS"
        }
    }
    if (-not (Test-CompatibleNode)) {
        throw "Frontend requires the locked Node 22.12+ runtime. Install a compatible LTS release."
    }

    if (-not (Test-CompatiblePnpm)) {
        if ($SkipToolInstall) {
            throw "Frontend requires pnpm 10.13.1. Install it or rerun without -SkipToolInstall."
        }
        if (Test-Tool "corepack") {
            & corepack enable
            if ($LASTEXITCODE -eq 0) {
                & corepack prepare pnpm@10.13.1 --activate
            }
        }
        if (-not (Test-CompatiblePnpm)) {
            & npm install --global pnpm@10.13.1
            Refresh-ProcessPath
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-CompatiblePnpm)) {
            throw "pnpm 10.13.1 could not be installed."
        }
    }
}

& $VenvPython -m pip --version *> $null
if ($LASTEXITCODE -ne 0) {
    & $VenvPython -m ensurepip --upgrade
    if ($LASTEXITCODE -ne 0) { throw "Could not bootstrap pip in .venv." }
}

if ($ValidateOnly) {
    Write-Host "BiliLens setup prerequisites are valid. No dependencies were changed."
    return
}

& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Could not update pip." }

if (Test-Path -LiteralPath (Join-Path $Root "requirements.lock")) {
    & $VenvPython -m pip install -r (Join-Path $Root "requirements.lock")
    if ($LASTEXITCODE -eq 0) {
        & $VenvPython -m pip install -e . --no-deps --no-build-isolation
    }
} elseif (Test-Path -LiteralPath (Join-Path $Root "pyproject.toml")) {
    $projectText = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
    if ($projectText -match '(?ms)^\[project\.optional-dependencies\].*?^dev\s*=') {
        & $VenvPython -m pip install -e ".[dev]"
    } else {
        & $VenvPython -m pip install -e .
        if ($LASTEXITCODE -eq 0) {
            & $VenvPython -m pip install pytest pytest-asyncio httpx
        }
    }
} elseif (Test-Path -LiteralPath (Join-Path $Root "backend\requirements.txt")) {
    & $VenvPython -m pip install -r (Join-Path $Root "backend\requirements.txt")
    if ($LASTEXITCODE -eq 0) {
        & $VenvPython -m pip install pytest pytest-asyncio httpx
    }
} else {
    throw "No pyproject.toml or backend/requirements.txt was found."
}
if ($LASTEXITCODE -ne 0) { throw "Backend dependency installation failed." }

if (-not $SkipFrontend) {
    Push-Location (Join-Path $Root "frontend")
    try {
        if (Test-Path -LiteralPath "pnpm-lock.yaml") {
            & pnpm install --frozen-lockfile
        } else {
            & pnpm install
        }
        if ($LASTEXITCODE -ne 0) { throw "Frontend dependency installation failed." }
        & pnpm build
        if ($LASTEXITCODE -ne 0) { throw "Frontend build failed." }
    } finally {
        Pop-Location
    }
}

Write-Host "BiliLens setup complete."
Write-Host "Next: Copy-Item .env.example .env; then .\scripts\run.ps1"
Write-Host "Tailscale is not configured automatically and no public access was opened."
