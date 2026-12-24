@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0phone_bridge_gui.py"
) else (
    python "%~dp0phone_bridge_gui.py"
)
if errorlevel 1 pause
