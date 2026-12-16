# Install or update the Polymarket US bot (beta) on Windows. No Git needed.
#
# Run through install_us_bot.bat. Safe to run again to update: your settings,
# keys and trade history live outside the app folder and are kept.
#
#   %LOCALAPPDATA%\PolymarketUSBot\
#       app\            the program (replaced on every update)
#       .venv\          its own Python environment
#       config.env      your settings (created once, never overwritten)
#       secrets.env     your API keys (created empty once, never overwritten)
#       data\pmus.db    every decision and trade
#       logs\           log files
#
# It never turns on real money: the bot starts in dry run, and live trading
# needs your own keys plus the "Arm real money" step.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Owner = 'holdenluke-5'
$RepoName = 'polymarket-crypto'
$Branch = 'polymarket-us-beta'
$AppHome = Join-Path $env:LOCALAPPDATA 'PolymarketUSBot'
$App = Join-Path $AppHome 'app'
$Venv = Join-Path $AppHome '.venv'
$Py = Join-Path $Venv 'Scripts\python.exe'

function Say($t) { Write-Host $t }

function Find-Python {
    $cands = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in '-3.12', '-3.11', '-3.10', '-3') { $cands += ,@('py', $v) }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) { $cands += ,@('python') }
    # The paper trader's Python, as a last resort.
    $cfg = Join-Path $env:LOCALAPPDATA 'PolymarketCrypto\repository\.venv\pyvenv.cfg'
    if (Test-Path $cfg) {
        $line = Get-Content $cfg | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
        if ($line) {
            $exe = Join-Path (($line -split '=', 2)[1].Trim()) 'python.exe'
            if (Test-Path $exe) { $cands += ,@($exe) }
        }
    }
    foreach ($c in $cands) {
        $ErrorActionPreference = 'Continue'
        $ver = & $c[0] @($c | Select-Object -Skip 1) -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        $ErrorActionPreference = 'Stop'
        if ($LASTEXITCODE -eq 0 -and $ver) {
            $parts = "$ver".Trim().Split('.')
            if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10) { return ,$c }
        }
    }
    return $null
}

New-Item -ItemType Directory -Force -Path $AppHome | Out-Null

Say 'Downloading the Polymarket US bot from GitHub...'
$info = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$Owner/$RepoName/commits/$Branch" -Headers @{ 'User-Agent' = 'pmus-installer' }
$sha = $info.sha
$work = Join-Path $env:TEMP ('pmus-install-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
try {
    $zip = Join-Path $work 'app.zip'
    Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/$Owner/$RepoName/zip/$sha" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $work -Force
    $src = (Get-ChildItem $work -Directory | Select-Object -First 1).FullName
    if (-not (Test-Path (Join-Path $src 'pmus\runner.py'))) { throw 'The download does not look like the bot.' }
    if ((Test-Path $Py) -and (Test-Path (Join-Path $App 'pmus'))) {
        # A running bot keeps its old code in memory: ask it to stop first.
        Say 'Stopping the running bot so the update can load...'
        $env:PYTHONPATH = $App
        $ErrorActionPreference = 'Continue'
        & $Py -m pmus stop 2>$null | Out-Null
        $ErrorActionPreference = 'Stop'
        Start-Sleep -Seconds 8
    }
    if (Test-Path $App) { Remove-Item $App -Recurse -Force }
    Move-Item $src $App
    Set-Content -Path (Join-Path $App 'VERSION_COMMIT') -Value $sha -Encoding ascii
} finally {
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
}
Say "  Version $($sha.Substring(0,7)) installed in $App"

if (-not (Test-Path $Py)) {
    $found = Find-Python
    if (-not $found) {
        Say ''
        Say 'Python 3.10 or newer was not found. Install it from https://www.python.org/downloads/'
        Say '(tick "Add python.exe to PATH"), then run this installer again.'
        exit 1
    }
    Say "Creating the bot's Python environment with $($found -join ' ')..."
    & $found[0] @($found | Select-Object -Skip 1) -m venv $Venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
}

Say 'Installing the signing library used for real-money mode (cryptography)...'
$ErrorActionPreference = 'Continue'
& $Py -m pip install --disable-pip-version-check --quiet --upgrade 'cryptography>=42' 2>$null
$pipOk = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = 'Stop'
if (-not $pipOk) { Say '  Could not install it right now. Dry run works without it; live mode needs it (run the installer again later).' }

$env:PYTHONPATH = $App
& $Py -c "from pmus import config; config.ensure_files()"

# Shortcuts: two on the desktop, the rest in the app's folder.
$shell = New-Object -ComObject WScript.Shell
function New-Shortcut($path, $target, $desc) {
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath = $target
    $lnk.WorkingDirectory = $AppHome
    $lnk.Description = $desc
    $lnk.Save()
}
$tools = Join-Path $App 'tools\windows'
$desktop = [Environment]::GetFolderPath('Desktop')
New-Shortcut (Join-Path $desktop 'Polymarket US Bot.lnk') (Join-Path $tools 'start_us_bot.bat') 'Start the Polymarket US bot (dry run unless armed)'
# One-click updates: a copy of the updater outside the app folder (the app
# folder is replaced on every update), with a desktop shortcut.
$updater = Join-Path $AppHome 'update_us_bot.bat'
Copy-Item (Join-Path $tools 'install_us_bot.bat') $updater -Force
New-Shortcut (Join-Path $desktop 'Update Polymarket US Bot.lnk') $updater 'Download and install the newest version (keeps your settings, keys and history)'
New-Shortcut (Join-Path $desktop 'Polymarket US Bot - Stop.lnk') (Join-Path $tools 'stop_us_bot.bat') 'Stop the Polymarket US bot'
New-Shortcut (Join-Path $AppHome 'Edit settings.lnk') (Join-Path $env:WINDIR 'notepad.exe') 'Open config.env'
$s = $shell.CreateShortcut((Join-Path $AppHome 'Edit settings.lnk')); $s.Arguments = '"' + (Join-Path $AppHome 'config.env') + '"'; $s.Save()
New-Shortcut (Join-Path $AppHome 'Add API keys.lnk') (Join-Path $env:WINDIR 'notepad.exe') 'Open secrets.env'
$s = $shell.CreateShortcut((Join-Path $AppHome 'Add API keys.lnk')); $s.Arguments = '"' + (Join-Path $AppHome 'secrets.env') + '"'; $s.Save()
New-Shortcut (Join-Path $AppHome 'Arm real money.lnk') (Join-Path $tools 'arm_real_money.bat') 'Turn on real-money trading (asks you to type ARM)'
New-Shortcut (Join-Path $AppHome 'Arm strategy 24 (Kalshi pair).lnk') (Join-Path $tools 'arm_strategy24.bat') 'Allow real strategy 24 orders on Polymarket US and Kalshi (asks you to type ARM)'
New-Shortcut (Join-Path $AppHome 'Disarm real money.lnk') (Join-Path $tools 'disarm_real_money.bat') 'Turn off real-money trading'
New-Shortcut (Join-Path $AppHome 'Resume trading.lnk') (Join-Path $tools 'resume_trading.bat') 'Clear a halt after checking'
New-Shortcut (Join-Path $AppHome 'Check connections.lnk') (Join-Path $tools 'check_us_bot.bat') 'Read-only test of prices and your account'

# The desktop app (2026-12-12): the status page in its own window with the
# Bitcoin icon ("Polymarket Bot" on the desktop and in the Start menu). Kept in
# desktop_app\ outside the program folder; its window profile is kept too.
$DeskApp = Join-Path $AppHome 'desktop_app'
New-Item -ItemType Directory -Force -Path $DeskApp | Out-Null
Get-ChildItem (Join-Path $tools 'desktop_app') -File | Copy-Item -Destination $DeskApp -Force
$ErrorActionPreference = 'Continue'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $DeskApp 'create_shortcuts.ps1') | Out-Null
$ErrorActionPreference = 'Stop'

Say ''
Say 'Checking connections (read-only)...'
$ErrorActionPreference = 'Continue'
& $Py -m pmus check
$ErrorActionPreference = 'Stop'

Say ''
Say 'Starting the bot in a new window (dry run: no real orders)...'
Start-Process -FilePath (Join-Path $tools 'start_us_bot.bat') -WorkingDirectory $AppHome
Say "Done. Status page: http://127.0.0.1:7870   Settings and keys: $AppHome"
