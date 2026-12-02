@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  where py >nul 2>nul
  if errorlevel 1 (
    python -m venv .venv
  ) else (
    py -3.12 -m venv .venv
  )
)
if not exist ".venv\Scripts\python.exe" (
  echo Python 3.12 is required. Install it and run setup.cmd again.
  exit /b 2
)

set "REQ=requirements.txt"
if /i "%~1"=="cuda" set "REQ=requirements-cuda.txt"
".venv\Scripts\python.exe" -m pip install -r "%REQ%"
if errorlevel 1 exit /b 1
call run.cmd --config config.studio.yaml doctor
exit /b %errorlevel%
