@echo off
rem Update the paper bot from GitHub and run its tests on this PC (paper only).
rem No Git needed. Safe to run any time: nothing is copied unless every file
rem the update changes still matches a GitHub version. The app restarts itself
rem once no trade is open.
setlocal
set "SCRIPT=%TEMP%\update_paper_bot.ps1"
echo Getting the update script from GitHub...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $c=Invoke-RestMethod -UseBasicParsing -Headers @{'User-Agent'='paper-bot-updater'} -Uri 'https://api.github.com/repos/holdenluke-5/polymarket-crypto/commits/holdenluke-5-btc-paper-prototype'; Invoke-WebRequest -UseBasicParsing -Uri ('https://raw.githubusercontent.com/holdenluke-5/polymarket-crypto/' + $c.sha + '/tools/update_paper_bot.ps1') -OutFile $env:SCRIPT"
if errorlevel 1 (echo Could not download the update script from GitHub. & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%"
echo.
pause
