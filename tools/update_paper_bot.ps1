# Update the installed paper bot from GitHub, safely (Windows, 2026-12-08).
#
# Run through tools\update_paper_bot.bat. It fetches the bot's branch from
# Luke's fork and moves the installed checkout
# (%LOCALAPPDATA%\PolymarketCrypto\repository) onto it.
#
# - A clean checkout behind the branch: fast-forward (a plain "git pull").
# - A checkout whose files were updated by hand-copied zips (its git HEAD is
#   still an old commit, so every update shows as "uncommitted changes"):
#   the files are compared, ignoring line endings, with each recent commit
#   on the branch. Only when they match one exactly is the checkout moved
#   onto the branch, so nothing of Luke's is lost. Otherwise nothing changes
#   and the differing files are listed.
# - Then the unit tests run on this PC (they need the real libraries, which
#   the cloud sandbox doesn't have) and the result is saved under logs\.
#
# Paper only: it touches no setting, key, balance or trade. The running app
# notices the new code and restarts itself when no trade is open.

$ErrorActionPreference = 'Stop'
$AppHome = Join-Path $env:LOCALAPPDATA 'PolymarketCrypto'
$Repo = Join-Path $AppHome 'repository'
$Logs = Join-Path $AppHome 'logs'
$Url = 'https://github.com/holdenluke-5/polymarket-crypto.git'
$Branch = 'holdenluke-5-btc-paper-prototype'

# Native commands write warnings to stderr, which Windows PowerShell 5.1 turns
# into terminating errors under 'Stop'; run them under 'Continue' and judge
# them by their exit code instead.
function Git {
    $ErrorActionPreference = 'Continue'
    $out = & git -C $Repo -c core.autocrlf=true -c core.safecrlf=false @args 2>$null
    if ($LASTEXITCODE -ne 0) { throw "git $args failed (exit $LASTEXITCODE)" }
    $out
}
function Say($text) { Write-Host $text }

if (-not (Test-Path (Join-Path $Repo '.git'))) { throw "No git checkout at $Repo." }
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

Say 'Fetching the latest version from GitHub...'
Git fetch --quiet $Url $Branch
$new = (Git rev-parse FETCH_HEAD).Trim()
$head = (Git rev-parse HEAD).Trim()
Say "  GitHub: $($new.Substring(0,7))   this PC's git: $($head.Substring(0,7))"

$dirty = Git status --porcelain --untracked-files=no
$moved = $false
if (-not $dirty) {
    if ($head -eq $new) {
        Say 'Already up to date.'
    } else {
        $ErrorActionPreference = 'Continue'
        & git -C $Repo merge-base --is-ancestor $head $new 2>$null
        $ErrorActionPreference = 'Stop'
        if ($LASTEXITCODE -ne 0) { throw 'This PC has commits that GitHub does not; not updating.' }
        Git checkout --quiet -B $Branch $new
        $moved = $true
    }
} else {
    # Hand-copied updates: find the commit these files equal (ignoring CRLF).
    $tmpIndex = Join-Path $env:TEMP ("pb-index-" + [guid]::NewGuid())
    $match = $null
    try {
        # Stage the working tree as it is into a throwaway index (the real
        # index is not touched), then compare it with each recent commit.
        # Only changed or missing files count: stray untracked files are kept.
        $env:GIT_INDEX_FILE = $tmpIndex
        Git read-tree $new
        Git add --all --ignore-errors -- .
        foreach ($sha in (Git rev-list --max-count=40 $new)) {
            $diff = Git diff --cached --name-only --diff-filter=MD $sha
            if (-not $diff) { $match = $sha; break }
        }
    } finally {
        Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
        Remove-Item $tmpIndex -ErrorAction SilentlyContinue
    }
    if (-not $match) {
        Say ''
        Say "STOPPED: this PC's files don't match any version on GitHub, so nothing was changed."
        Say 'Files that differ from the GitHub version:'
        Git diff --stat --ignore-cr-at-eol $new | ForEach-Object { Say "  $_" }
        exit 2
    }
    Say "  This PC's files equal GitHub commit $($match.Substring(0,7)); moving git onto the branch."
    $stamp = Get-Date -Format 'yyyy-MM-dd-HHmm'
    Git status --porcelain | Out-File (Join-Path $Logs "git-status-before-$stamp.txt") -Encoding utf8
    Git config core.autocrlf true
    Git checkout --quiet --force -B $Branch $new
    $moved = $true
}

$after = (Git rev-parse HEAD).Trim()
$left = Git status --porcelain --untracked-files=no
Say "Installed version: $($after.Substring(0,7)) on $Branch."
if ($left) { Say 'Note: git still lists changed files:'; Say $left }

# Unit tests on this PC.
$py = Join-Path $Repo '.venv\Scripts\python.exe'
if (Test-Path $py) {
    $ErrorActionPreference = 'Continue'
    & $py -c "import pytest, pytest_asyncio" 2>$null
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) {
        Say 'Installing the test runner (pytest) into the app''s Python...'
        $ErrorActionPreference = 'Continue'
        & $py -m pip install --disable-pip-version-check --quiet 'pytest==8.3.3' 'pytest-asyncio==0.24.0' 2>$null
        $ErrorActionPreference = 'Stop'
    }
    $log = Join-Path $Logs ("tests-" + (Get-Date -Format 'yyyy-MM-dd-HHmm') + '.txt')
    Say 'Running the unit tests (about a minute)...'
    Push-Location $Repo
    $ErrorActionPreference = 'Continue'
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
