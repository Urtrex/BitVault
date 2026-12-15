@echo off
rem BitVault launcher - starts the desktop app without a console window.
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "gui.py"
) else (
    start "" pythonw "gui.py"
)
exit /b 0
