@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" call setup.cmd
if not exist ".venv\Scripts\python.exe" exit /b 2
".venv\Scripts\python.exe" -u studio\run.py %*
exit /b %errorlevel%
