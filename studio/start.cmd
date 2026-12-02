@echo off
"%SystemRoot%\System32\chcp.com" 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment is not ready. Run setup.ps1 and check the error.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" run.py
pause
