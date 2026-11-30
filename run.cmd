@echo off
rem Launcher: all user-facing messages come from Python (UTF-8), this file stays ASCII.
"%SystemRoot%\System32\chcp.com" 65001 >nul
setlocal
cd /d "%~dp0"

set "HF_HOME=%CD%\data\hf"
set "HF_HUB_DISABLE_SYMLINKS_WARNING=1"
set "HF_HUB_DISABLE_XET=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PATH=%CD%\.venv\Lib\site-packages\nvidia\cublas\bin;%CD%\.venv\Lib\site-packages\nvidia\cudnn\bin;%CD%\.venv\Lib\site-packages\nvidia\cuda_nvrtc\bin;%PATH%"

if not exist ".venv\Scripts\python.exe" (
  echo [error] .venv not found. Run setup first.
  exit /b 2
)

if "%~1"=="" (
  ".venv\Scripts\python.exe" -u -m pipeline doctor
) else (
  ".venv\Scripts\python.exe" -u -m pipeline %*
)
exit /b %errorlevel%
