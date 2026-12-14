@echo off
setlocal
REM Run the portable Meraki auditor with the Windows Python launcher.
where py >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    py -3 "%~dp0meraki-wifi-health.pyz" %*
    exit /b %ERRORLEVEL%
)
where python >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    python "%~dp0meraki-wifi-health.pyz" %*
    exit /b %ERRORLEVEL%
)
echo ERROR: Python 3.10+ not found. Install it from https://www.python.org/downloads/ >&2
exit /b 1
