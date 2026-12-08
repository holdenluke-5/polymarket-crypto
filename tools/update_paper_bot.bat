@echo off
rem Update the paper bot from GitHub and run its tests on this PC (paper only).
rem Safe to run any time: it changes nothing unless this PC's files match a
rem version on GitHub. The app restarts itself once no trade is open.
setlocal
set "REPO=%LOCALAPPDATA%\PolymarketCrypto\repository"
set "URL=https://github.com/holdenluke-5/polymarket-crypto.git"
set "BRANCH=holdenluke-5-btc-paper-prototype"
where git >nul 2>nul || (echo Git is not installed or not on PATH. & pause & exit /b 1)
if not exist "%REPO%\.git" (echo No paper bot found at %REPO%. & pause & exit /b 1)
echo Getting the update script from GitHub...
git -C "%REPO%" fetch --quiet "%URL%" "%BRANCH%" || (echo Could not reach GitHub. & pause & exit /b 1)
git -C "%REPO%" show FETCH_HEAD:tools/update_paper_bot.ps1 > "%TEMP%\update_paper_bot.ps1" || (echo The update script is missing on GitHub. & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%TEMP%\update_paper_bot.ps1"
echo.
pause
