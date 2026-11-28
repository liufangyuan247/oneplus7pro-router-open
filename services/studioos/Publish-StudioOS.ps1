param(
    [string]$Workspace = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path,
    [string]$TargetHost = 'root@192.168.2.1',
    [int]$Port = 8022,
    [switch]$SkipBuild
)
$ErrorActionPreference = 'Stop'
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$python = Join-Path $Workspace '.venv/Scripts/python.exe'
if (-not $SkipBuild) {
    Push-Location (Join-Path $Workspace 'tools/ui-builder')
    try {
        & npm.cmd ci --ignore-scripts --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw 'UI compiler installation failed' }
        & npm.cmd install --no-save --package-lock=false --ignore-scripts --no-audit --no-fund --force '@esbuild/linux-arm64@0.25.12' '@tailwindcss/oxide-linux-arm64-gnu@4.3.3'
        if ($LASTEXITCODE -ne 0) { throw 'ARM64 compiler installation failed' }
    } finally { Pop-Location }
    $env:PYTHONPATH = Join-Path $Workspace 'apps/api'
    & $python -X utf8 -m app.services.application_installation --prewarm
    if ($LASTEXITCODE -ne 0) { throw 'Application source validation failed' }
}
$output = Join-Path ([System.IO.Path]::GetTempPath()) ('studioos-release-' + [guid]::NewGuid().ToString('N'))
& $python (Join-Path $PSScriptRoot 'package-release.py') $Workspace $output
if ($LASTEXITCODE -ne 0) { throw 'Release packaging failed' }
& ssh -o BatchMode=yes -p $Port $TargetHost 'mkdir -p router-apps/studioos/updates/incoming'
if ($LASTEXITCODE -ne 0) { throw 'Cannot access release inbox' }
foreach ($file in @('release.tar.gz', 'release.json')) {
    & scp -q -P $Port (Join-Path $output $file) "${TargetHost}:router-apps/studioos/updates/incoming/$file"
    if ($LASTEXITCODE -ne 0) { throw "Release upload failed: $file" }
}
& scp -q -P $Port (Join-Path $output 'update.json') "${TargetHost}:router-apps/studioos/updates/incoming/update.pending"
if ($LASTEXITCODE -ne 0) { throw 'Release descriptor upload failed' }
"from pathlib import Path; import os; p=Path.home()/'router-apps/studioos/updates/incoming'; os.replace(p/'update.pending',p/'update.json')" |
    & ssh -o BatchMode=yes -p $Port $TargetHost 'python -'
if ($LASTEXITCODE -ne 0) { throw 'Release publication failed' }
Write-Output "Published to the phone inbox. The updater installs it when idle. Local package: $output"
