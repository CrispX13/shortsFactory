@echo off
call "%~dp0run.cmd" --config config.studio.yaml studio %*
exit /b %errorlevel%
