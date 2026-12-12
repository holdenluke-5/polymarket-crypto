# Puts a "Polymarket Bot" shortcut with the Bitcoin icon on the desktop and in
# the Start menu. Safe to run again.
$ErrorActionPreference = 'Stop'
$Here  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Icon  = Join-Path $Here 'bitcoin.ico'
$Vbs   = Join-Path $Here 'launch.vbs'
$shell = New-Object -ComObject WScript.Shell
$places = @(
    [Environment]::GetFolderPath('Desktop'),
    (Join-Path ([Environment]::GetFolderPath('StartMenu')) 'Programs')
)
foreach ($dir in $places) {
    $lnk = $shell.CreateShortcut((Join-Path $dir 'Polymarket Bot.lnk'))
    $lnk.TargetPath = Join-Path $env:WINDIR 'System32\wscript.exe'
    $lnk.Arguments = '"' + $Vbs + '"'
    $lnk.WorkingDirectory = $Here
    $lnk.IconLocation = "$Icon,0"
    $lnk.Description = 'Polymarket US bot: status window (starts the bot if it is not running)'
    $lnk.Save()
}
Write-Host 'Done: "Polymarket Bot" is on your desktop and in the Start menu.'
Write-Host 'Tip: right-click the open window''s taskbar icon and choose "Pin to taskbar".'
