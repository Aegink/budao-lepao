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
echo ============================================================
echo         Sports World environment check - no recording
echo ============================================================
echo.
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo ERROR: Project Python environment was not found.
    echo Install Python 3.12 and the project requirements as described in README.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -u "%~dp0campus_run.py" --app sports-world --vm-index 1 --check %*
set "RUN_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %RUN_EXIT%
