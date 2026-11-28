@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if errorlevel 1 (
    echo ERROR: Cannot open the project folder.
    pause
    exit /b 1
)
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "CONSOLE_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%CONSOLE_PYTHON%" (
    echo ERROR: Project Python environment was not found.
    echo Install Python 3.12 and the project requirements as described in README.
    pause
    exit /b 1
)
echo Starting the local Web console. The browser will open automatically.
"%CONSOLE_PYTHON%" -u "%~dp0web_launcher.py" --open-browser %*
set "CONSOLE_EXIT=%ERRORLEVEL%"
if not "%CONSOLE_EXIT%"=="0" pause
exit /b %CONSOLE_EXIT%
