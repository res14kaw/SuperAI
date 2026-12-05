@echo off
setlocal
call "%~dp0start_superai.bat" --repair %*
exit /b %errorlevel%
