# Update the installed paper bot from GitHub, safely (Windows, no Git needed).
#
# Run through tools\update_paper_bot.bat. Luke's PC has no Git program, so
# this works from GitHub's zip downloads of the bot's branch on his fork:
#
# 1. Download the branch as it is now ("new") and the version this PC was
#    last updated to ("base": the commit in repository\.installed_commit, or
#    the 2026-12-04 update if that file doesn't exist yet).
# 2. Check every file the update touches. A PC file is replaced only when it
#    equals the base version or already equals the new one (line endings
#    ignored). If any file differs from both, Luke changed it: nothing is
#    copied and the files are listed.
# 3. Back the replaced files up to repository\backup_<date>\, copy the new
#    ones in, and record the new commit in repository\.installed_commit.
# 4. Run the unit tests with the app's own Python (installing pytest if it's
#    missing) and save the log under logs\.
#
# Paper only: it touches no setting, key, balance or trade. The running app
# notices the new code and restarts itself when no trade is open.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Owner = 'holdenluke-5'
$RepoName = 'polymarket-crypto'
$Branch = 'holdenluke-5-btc-paper-prototype'
# The version the PC got from the 2026-12-04 zip (equal to this commit's files).
$DefaultBase = '00dafffbd73468227ac70ead3c74103089cfc266'
$AppHome = Join-Path $env:LOCALAPPDATA 'PolymarketCrypto'
$Repo = Join-Path $AppHome 'repository'
$Logs = Join-Path $AppHome 'logs'
$Marker = Join-Path $Repo '.installed_commit'

function Say($text) { Write-Host $text }

function Get-Tree([string]$ref, [string]$into) {
    $zip = "$into.zip"
    Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/$Owner/$RepoName/zip/$ref" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $into -Force
    Remove-Item $zip
    # The zip holds one top folder (polymarket-crypto-<ref>).
    return (Get-ChildItem $into -Directory | Select-Object -First 1).FullName
}

function Get-Files([string]$root) {
    $map = @{}
    Get-ChildItem $root -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($root.Length + 1)
        $map[$rel] = $_.FullName
    }
    return $map
}

# Content with line endings normalized, as a hash (missing file -> $null).
$Latin1 = [Text.Encoding]::GetEncoding(28591)  # maps every byte to one char and back
$Sha = [Security.Cryptography.SHA256]::Create()
function Get-Norm([string]$path) {
    if (-not $path -or -not (Test-Path -LiteralPath $path)) { return $null }
    $text = $Latin1.GetString([IO.File]::ReadAllBytes($path)).Replace("`r`n", "`n")
    return [BitConverter]::ToString($Sha.ComputeHash($Latin1.GetBytes($text)))
}

if (-not (Test-Path $Repo)) { throw "No paper bot found at $Repo." }
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

Say 'Checking GitHub for the latest version...'
$info = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$Owner/$RepoName/commits/$Branch" -Headers @{ 'User-Agent' = 'paper-bot-updater' }
$new = $info.sha
$base = $DefaultBase
if (Test-Path $Marker) { $base = (Get-Content $Marker -Raw).Trim() }
Say "  Latest on GitHub: $($new.Substring(0,7))   this PC: $($base.Substring(0,7))"

$work = Join-Path $env:TEMP ('paper-bot-update-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
$moved = $false
try {
    if ($new -eq $base) {
        Say 'Already up to date.'
    } else {
        Say 'Downloading the new version and the one this PC has...'
        $newRoot = Get-Tree $new (Join-Path $work 'new')
        $baseRoot = Get-Tree $base (Join-Path $work 'base')
        $newFiles = Get-Files $newRoot
        $baseFiles = Get-Files $baseRoot

        $toCopy = @(); $toDelete = @(); $conflicts = @()
        foreach ($rel in $newFiles.Keys) {
            if ($baseFiles.ContainsKey($rel) -and
                (Get-FileHash -LiteralPath $newFiles[$rel]).Hash -eq (Get-FileHash -LiteralPath $baseFiles[$rel]).Hash) {
                continue  # the update doesn't touch it
            }
            $nHash = Get-Norm $newFiles[$rel]
            $bHash = if ($baseFiles.ContainsKey($rel)) { Get-Norm $baseFiles[$rel] } else { $null }
            $pcHash = Get-Norm (Join-Path $Repo $rel)
            if ($pcHash -eq $nHash) { continue }  # already new
            if ($pcHash -eq $bHash) { $toCopy += $rel } else { $conflicts += $rel }
        }
        foreach ($rel in $baseFiles.Keys) {
            if ($newFiles.ContainsKey($rel)) { continue }
            $pc = Join-Path $Repo $rel
            if (-not (Test-Path -LiteralPath $pc)) { continue }
            if ((Get-Norm $pc) -eq (Get-Norm $baseFiles[$rel])) { $toDelete += $rel } else { $conflicts += $rel }
        }

        if ($conflicts.Count) {
            Say ''
            Say "STOPPED: these files on this PC differ from both GitHub versions, so nothing was changed:"
            $conflicts | Sort-Object | ForEach-Object { Say "  $_" }
            exit 2
        }

        if ($toCopy.Count -or $toDelete.Count) {
            $backup = Join-Path $Repo ('backup_' + (Get-Date -Format 'yyyy-MM-dd-HHmm'))
            foreach ($rel in @($toCopy + $toDelete)) {
                $pc = Join-Path $Repo $rel
                if (Test-Path -LiteralPath $pc) {
                    $dest = Join-Path $backup $rel
                    New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
                    Copy-Item -LiteralPath $pc -Destination $dest -Force
                }
            }
            foreach ($rel in $toCopy) {
                $dest = Join-Path $Repo $rel
                New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
                Copy-Item -LiteralPath $newFiles[$rel] -Destination $dest -Force
            }
            foreach ($rel in $toDelete) { Remove-Item -LiteralPath (Join-Path $Repo $rel) -Force }
            Say "Updated $($toCopy.Count) files (removed $($toDelete.Count)); originals backed up in $backup"
            $moved = $true
        } else {
            Say 'No files needed changing.'
        }
        Set-Content -Path $Marker -Value $new -Encoding ascii
        Say "Installed version: $($new.Substring(0,7))."
    }
} finally {
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
}

# Unit tests on this PC.
$py = Join-Path $Repo '.venv\Scripts\python.exe'
if (Test-Path $py) {
    $ErrorActionPreference = 'Continue'
    & $py -c "import pytest, pytest_asyncio" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Say 'Installing the test runner (pytest) into the app''s Python...'
        & $py -m pip install --disable-pip-version-check --quiet 'pytest==8.3.3' 'pytest-asyncio==0.24.0' 2>$null
    }
    $log = Join-Path $Logs ("tests-" + (Get-Date -Format 'yyyy-MM-dd-HHmm') + '.txt')
    Say 'Running the unit tests (a minute or two)...'
    Push-Location $Repo
    try {
        & $py -m pytest tests/unit -q -p no:cacheprovider *>&1 | ForEach-Object { "$_" } | Out-File $log -Encoding utf8
    } finally { Pop-Location; $ErrorActionPreference = 'Stop' }
    $summary = (Get-Content $log | Select-String -Pattern '(passed|failed|error)' | Select-Object -Last 1)
    Say "Tests: $summary"
    Say "Full test log: $log"
    Get-Content $log | Select-String -Pattern '^(FAILED|ERROR) ' | Select-Object -First 25 | ForEach-Object { Say "  $_" }
} else {
    Say "No app Python at $py; skipped the tests."
}

if ($moved) { Say 'The app restarts by itself within a minute or two, as soon as no trade is open.' }
