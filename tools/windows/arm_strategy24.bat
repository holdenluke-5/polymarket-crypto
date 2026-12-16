@echo off
setlocal
set "HOMEDIR=%LOCALAPPDATA%\PolymarketUSBot"
set "PYTHONPATH=%HOMEDIR%\app"
cd /d "%HOMEDIR%"
"%HOMEDIR%\.venv\Scripts\python.exe" -m pmus arm-xpair
echo.
pause
