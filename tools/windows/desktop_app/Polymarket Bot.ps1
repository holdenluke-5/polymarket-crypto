# Polymarket Bot desktop app: opens the bot's status page in its own window
# (Microsoft Edge app mode, no tabs or address bar) with the Bitcoin icon.
# If the bot isn't running yet, it starts it first (minimized console).
# Closing this window does NOT stop the bot.

$ErrorActionPreference = 'Stop'
$Here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppHome = Split-Path -Parent $Here
$Url     = 'http://127.0.0.1:7870/'
$Start   = Join-Path $AppHome 'app\tools\windows\start_us_bot.bat'
$Py      = Join-Path $AppHome '.venv\Scripts\python.exe'
$WinProfile = Join-Path $Here 'window-profile'

Add-Type -AssemblyName System.Windows.Forms

function Test-Bot {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri ($Url + 'api/status') -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Show-Error($text) {
    [System.Windows.Forms.MessageBox]::Show($text, 'Polymarket Bot', 'OK', 'Error') | Out-Null
}

if (-not (Test-Bot)) {
    if (-not (Test-Path $Py) -or -not (Test-Path $Start)) {
        Show-Error "The bot isn't installed (missing $Start). Run install_us_bot.bat first."
        exit 1
    }
    # Started directly (not through start_us_bot.bat) with --no-browser, so
    # the bot doesn't open a second window: this script opens it below.
    $env:PYTHONPATH = Join-Path $AppHome 'app'
    Start-Process -FilePath $Py -ArgumentList @('-m', 'pmus', 'run', '--no-browser') `
        -WorkingDirectory $AppHome -WindowStyle Minimized
    $ok = $false
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Seconds 2
        if (Test-Bot) { $ok = $true; break }
    }
    if (-not $ok) {
        Show-Error "The bot was started but its status page didn't answer within 90 seconds. Check the minimized Python window on the taskbar for an error."
        exit 1
    }
}

$edge = @(
    (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'),
    (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe'),
    (Join-Path $env:LOCALAPPDATA 'Microsoft\Edge\Application\msedge.exe')
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

if (-not $edge) {
    Show-Error 'Microsoft Edge was not found, so the app window cannot open. Opening the status page in your default browser instead.'
    Start-Process $Url
    exit 0
}

New-Item -ItemType Directory -Force -Path $WinProfile | Out-Null
Start-Process -FilePath $edge -ArgumentList @(
    "--app=$Url",
    "--user-data-dir=`"$WinProfile`"",
    '--window-size=1150,950',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-features=msEdgeSidebarV2,msHubApps'
)
