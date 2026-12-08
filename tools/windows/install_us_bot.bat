@echo off
rem Install or update the Polymarket US bot (beta). No Git needed.
rem It starts in DRY RUN: real prices, simulated trades, no orders.
setlocal
set "SCRIPT=%TEMP%\install_us_bot.ps1"
echo Getting the installer from GitHub...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $c=Invoke-RestMethod -UseBasicParsing -Headers @{'User-Agent'='pmus-installer'} -Uri 'https://api.github.com/repos/holdenluke-5/polymarket-crypto/commits/polymarket-us-beta'; Invoke-WebRequest -UseBasicParsing -Uri ('https://raw.githubusercontent.com/holdenluke-5/polymarket-crypto/' + $c.sha + '/tools/windows/install_us_bot.ps1') -OutFile $env:SCRIPT"
if errorlevel 1 (echo Could not download the installer from GitHub. & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%"
echo.
pause
