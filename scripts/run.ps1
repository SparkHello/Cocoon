[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [int]$Port = 0,
    [switch]$SkipFrontendBuild
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    throw "The virtual environment is missing. Run .\scripts\setup.ps1 first."
}

function Get-LocalSetting {
    param([Parameter(Mandatory = $true)][string]$Name)
    $processValue = [Environment]::GetEnvironmentVariable($Name, "Process")
    if (-not [string]::IsNullOrWhiteSpace($processValue)) { return $processValue }
    $envFile = Join-Path $Root ".env"
    if (-not (Test-Path -LiteralPath $envFile)) { return $null }
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match "^\s*$([regex]::Escape($Name))\s*=\s*(.*?)\s*$") {
            return $Matches[1].Trim('"').Trim("'")
        }
    }
    return $null
}

if (-not $PSBoundParameters.ContainsKey("Port")) {
    $configuredPort = Get-LocalSetting "BILILENS_PORT"
    if ([string]::IsNullOrWhiteSpace($configuredPort)) {
        $Port = 8000
    } else {
        $parsedPort = 0
        if (-not [int]::TryParse($configuredPort, [ref]$parsedPort)) {
            throw "BILILENS_PORT must be an integer between 1 and 65535."
        }
        $Port = $parsedPort
    }
}
if ($Port -lt 1 -or $Port -gt 65535) {
    throw "Port must be between 1 and 65535."
}

if (-not $SkipFrontendBuild) {
    Push-Location (Join-Path $Root "frontend")
    try {
        & pnpm build
        if ($LASTEXITCODE -ne 0) { throw "Frontend build failed." }
    } finally {
        Pop-Location
    }
}

Set-Location $Root
Write-Host "BiliLens: http://127.0.0.1:$Port"
Write-Host "Optional phone access inside your tailnet: tailscale serve --bg http://127.0.0.1:$Port"
Write-Host "Do not enable Tailscale Funnel or router port forwarding."
if ($PSCmdlet.ShouldProcess("http://127.0.0.1:$Port", "start BiliLens")) {
    & $Python -m uvicorn backend.bililens.main:app --host 127.0.0.1 --port $Port
    exit $LASTEXITCODE
}
