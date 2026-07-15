[CmdletBinding()]
param(
    [string]$Backup,
    [string]$BackupDir,
    [string]$DatabasePath
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    throw "The virtual environment is missing. Run .\scripts\setup.ps1 first."
}
Set-Location $Root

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

$arguments = @((Join-Path $PSScriptRoot "db_maintenance.py"), "restore-check")
if (-not [string]::IsNullOrWhiteSpace($Backup)) {
    $arguments += @("--backup", $Backup)
} else {
    if ([string]::IsNullOrWhiteSpace($BackupDir)) {
        $configuredBackup = Get-LocalSetting "BILILENS_BACKUP_DIR"
        $BackupDir = if ($configuredBackup) { $configuredBackup } else { "D:\BiliLensBackups" }
    }
    $arguments += @("--backup-dir", $BackupDir)
}
if ([string]::IsNullOrWhiteSpace($DatabasePath)) {
    $configuredDatabase = Get-LocalSetting "BILILENS_DATABASE_PATH"
    $DatabasePath = if ($configuredDatabase) { $configuredDatabase } else { Join-Path $Root "data\bililens.sqlite3" }
}
if (Test-Path -LiteralPath $DatabasePath) {
    $arguments += @("--database", $DatabasePath)
}

& $Python @arguments
exit $LASTEXITCODE
