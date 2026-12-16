@echo off
title Polymarket US bot
setlocal
set "HOMEDIR=%LOCALAPPDATA%\PolymarketUSBot"
set "PYTHONPATH=%HOMEDIR%\app"
cd /d "%HOMEDIR%"
if not exist "%HOMEDIR%\.venv\Scripts\python.exe" (echo The bot is not installed. Run install_us_bot.bat first. & pause & exit /b 1)
"%HOMEDIR%\.venv\Scripts\python.exe" -m pmus run
if errorlevel 3 (echo. & echo You can close this window. & pause & exit /b 0)
echo.
echo The bot has stopped.
pause
