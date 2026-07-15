[CmdletBinding()]
param(
    [string]$DatabasePath,
    [string]$BackupDir,
    [switch]$AllowSameVolume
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

if ([string]::IsNullOrWhiteSpace($DatabasePath)) {
    $configuredDatabase = Get-LocalSetting "BILILENS_DATABASE_PATH"
    $DatabasePath = if ($configuredDatabase) { $configuredDatabase } else { Join-Path $Root "data\bililens.sqlite3" }
}
if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    $configuredBackup = Get-LocalSetting "BILILENS_BACKUP_DIR"
    $BackupDir = if ($configuredBackup) { $configuredBackup } else { "D:\BiliLensBackups" }
}

$arguments = @(
    (Join-Path $PSScriptRoot "db_maintenance.py"),
    "backup",
    "--database", $DatabasePath,
    "--backup-dir", $BackupDir
)
if ($AllowSameVolume) { $arguments += "--allow-same-volume" }

if (-not $AllowSameVolume) {
    Write-Warning "A different drive letter is only a volume-level check; verify that the backup target is a separate physical device."
}
Set-Location $Root
& $Python @arguments
exit $LASTEXITCODE
