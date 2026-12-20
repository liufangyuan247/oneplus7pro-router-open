[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$AdapterName = 'WLAN',
    [ValidateSet('Status', 'Disable', 'Restore')][string]$Action = 'Status'
)
$ErrorActionPreference = 'Stop'
$arpKeyword = '*PMARPOffload'
$arpAdapter = Get-NetAdapter -Name $AdapterName -ErrorAction Stop
$arpGuid = ([guid]$arpAdapter.InterfaceGuid).ToString('D')
$arpProperty = Get-NetAdapterAdvancedProperty -Name $AdapterName -RegistryKeyword $arpKeyword -ErrorAction Stop
$arpBackupFolder = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'OnePlusRouter\adapter-backups'
$arpBackupPath = Join-Path $arpBackupFolder ("$arpGuid.json")

if ($Action -eq 'Status') {
    [pscustomobject]@{ Adapter = $AdapterName; Property = $arpKeyword; Value = @($arpProperty.RegistryValue); DisplayValue = $arpProperty.DisplayValue; BackupExists = (Test-Path -LiteralPath $arpBackupPath) }
    return
}
$arpPrincipal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $arpPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run the requested adapter change in an administrator PowerShell.'
}
$arpBefore = @($arpProperty.RegistryValue)
if ($arpBefore.Count -ne 1 -or $arpBefore[0] -notin @('0', '1')) {
    throw 'Unsupported driver value; no changes were made.'
}
if ($Action -eq 'Disable' -and $arpBefore[0] -eq '0') {
    Write-Output 'ARP offload is already disabled; its original backup was preserved.'
    return
}
$arpDesired = '0'
if ($Action -eq 'Restore') {
    if (-not (Test-Path -LiteralPath $arpBackupPath -PathType Leaf)) { throw 'No original value was saved for this adapter.' }
    $arpBackup = Get-Content -LiteralPath $arpBackupPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($arpBackup.InterfaceGuid -ne $arpGuid -or $arpBackup.Keyword -ne $arpKeyword -or @($arpBackup.Value).Count -ne 1 -or $arpBackup.Value[0] -notin @('0', '1')) {
        throw 'The backup does not match this adapter and property.'
    }
    $arpDesired = [string]$arpBackup.Value[0]
}
if (-not $PSCmdlet.ShouldProcess($AdapterName, "Set $arpKeyword=$arpDesired and reconnect this adapter")) { return }
if ($Action -eq 'Disable' -and -not (Test-Path -LiteralPath $arpBackupPath)) {
    New-Item -ItemType Directory -Path $arpBackupFolder -Force | Out-Null
    $arpBackupData = @{ InterfaceGuid = $arpGuid; Keyword = $arpKeyword; Value = $arpBefore; SavedAt = [DateTimeOffset]::Now.ToString('o') }
    [IO.File]::WriteAllText($arpBackupPath + '.new', ($arpBackupData | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath ($arpBackupPath + '.new') -Destination $arpBackupPath
}
function Wait-ArpAdapter {
    for ($arpAttempt = 0; $arpAttempt -lt 30; $arpAttempt++) {
        if ((Get-NetAdapter -Name $AdapterName).Status -eq 'Up') { return }
        Start-Sleep -Seconds 1
    }
    throw 'The adapter did not reconnect within 30 seconds.'
}
try {
    Set-NetAdapterAdvancedProperty -Name $AdapterName -RegistryKeyword $arpKeyword -RegistryValue $arpDesired -NoRestart
    Restart-NetAdapter -Name $AdapterName -Confirm:$false
    Wait-ArpAdapter
    $arpActual = @((Get-NetAdapterAdvancedProperty -Name $AdapterName -RegistryKeyword $arpKeyword).RegistryValue)
    if ($arpActual.Count -ne 1 -or $arpActual[0] -ne $arpDesired) { throw 'The driver setting could not be verified.' }
} catch {
    $arpFailure = $_.Exception.Message
    try {
        Set-NetAdapterAdvancedProperty -Name $AdapterName -RegistryKeyword $arpKeyword -RegistryValue $arpBefore -NoRestart
        Restart-NetAdapter -Name $AdapterName -Confirm:$false
        Wait-ArpAdapter
        if (@((Get-NetAdapterAdvancedProperty -Name $AdapterName -RegistryKeyword $arpKeyword).RegistryValue)[0] -ne $arpBefore[0]) { throw 'Original driver value could not be verified.' }
    } catch { throw "Change failed ($arpFailure); rollback also failed: $($_.Exception.Message)" }
    throw "Change failed; original setting restored: $arpFailure"
}
[pscustomobject]@{ Adapter = $AdapterName; Property = $arpKeyword; Value = $arpDesired; BackupPath = $arpBackupPath }
