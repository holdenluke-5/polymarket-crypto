@echo off
rem Update the paper bot from GitHub and run its tests on this PC (paper only).
rem Safe to run any time: it changes nothing unless this PC's files match a
rem version on GitHub. The app restarts itself once no trade is open.
setlocal
set "REPO=%LOCALAPPDATA%\PolymarketCrypto\repository"
set "URL=https://github.com/holdenluke-5/polymarket-crypto.git"
set "BRANCH=holdenluke-5-btc-paper-prototype"
set "GIT_TERMINAL_PROMPT=0"

rem Git may not be on PATH: use the copy that came with Git for Windows,
rem GitHub Desktop or GitHub Copilot if there is one.
where git >nul 2>nul && goto havegit
set "GITEXE="
for %%P in ("%ProgramFiles%\Git\cmd\git.exe" "%LOCALAPPDATA%\Programs\Git\cmd\git.exe") do if exist "%%~P" set "GITEXE=%%~P"
if not defined GITEXE for /d %%D in ("%LOCALAPPDATA%\github-copilot-git-*" "%LOCALAPPDATA%\GitHubDesktop\app-*") do (
  for /r "%%~D" %%F in (git.exe) do if exist "%%F" if not defined GITEXE set "GITEXE=%%F"
)
if not defined GITEXE (echo Git was not found on this PC. & pause & exit /b 1)
for %%F in ("%GITEXE%") do set "PATH=%%~dpF;%PATH%"
echo Using Git at %GITEXE%
:havegit

if not exist "%REPO%\.git" (echo No paper bot found at %REPO%. & pause & exit /b 1)
echo Getting the update script from GitHub...
git -C "%REPO%" fetch --quiet "%URL%" "%BRANCH%" || (echo Could not reach GitHub. & pause & exit /b 1)
git -C "%REPO%" show FETCH_HEAD:tools/update_paper_bot.ps1 > "%TEMP%\update_paper_bot.ps1" || (echo The update script is missing on GitHub. & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%TEMP%\update_paper_bot.ps1"
echo.
pause
