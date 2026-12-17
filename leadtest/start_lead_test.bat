@echo off
title Kalshi lead test (simulation only)
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 leadtest.py
) else (
  python leadtest.py
)
pause
