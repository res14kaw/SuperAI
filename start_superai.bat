@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto bootstrap
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 goto launch

:bootstrap
set "VENV_MODE="
if exist ".venv\pyvenv.cfg" set "VENV_MODE=--upgrade"
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 goto fallback
py -3 -m venv %VENV_MODE% .venv
goto verify

:fallback
python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 goto missing_python
python -m venv %VENV_MODE% .venv

:verify
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 goto failed

:launch
rem The native launcher handles desktop authentication and the Ctrl+Shift+Space listener.
".venv\Scripts\python.exe" launcher.py %*
if errorlevel 1 goto failed
exit /b 0

:missing_python
echo Python 3.11 or later is required. Install 64-bit Python from python.org and reopen SuperAI.
:failed
echo SuperAI could not finish starting. See the message above and the logs in C:\SuperAI or %%LOCALAPPDATA%%\SuperAI.
if "%SUPERAI_NO_PAUSE%"=="1" exit /b 1
pause
exit /b 1
