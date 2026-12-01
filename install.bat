@echo off
setlocal DisableDelayedExpansion
set "REQUESTED_PYTHON=%~f1"
chcp 65001 >nul
cd /d "%~dp0"
if errorlevel 1 goto failed
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "VENV_PYTHON=.venv\Scripts\python.exe"
set "LOCAL_PYTHON=%~dp0.python-runtime\cpython-3.12-win-amd64\python.exe"
set "PYTHON_312="
set "PYTHON_TEST=import struct, sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and struct.calcsize('P') == 8 else 1)"
if exist "%VENV_PYTHON%" goto install_deps
if not defined REQUESTED_PYTHON goto find_python
call :select_python "%REQUESTED_PYTHON%"
if not defined PYTHON_312 goto invalid_explicit
goto create_venv

:find_python
call :select_python "%LOCAL_PYTHON%"
if defined PYTHON_312 goto create_venv
for /f "delims=" %%P in ('py -3.12-64 -c "import sys; print(sys.executable)" 2^>nul') do call :select_python "%%P"
if defined PYTHON_312 goto create_venv
for /f "delims=" %%P in ('py -3.12 -c "import sys; print(sys.executable)" 2^>nul') do call :select_python "%%P"
if defined PYTHON_312 goto create_venv
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)" 2^>nul') do call :select_python "%%P"
if defined PYTHON_312 goto create_venv
if defined UV_PYTHON_INSTALL_DIR call :find_uv_python "%UV_PYTHON_INSTALL_DIR%"
if not defined PYTHON_312 if defined APPDATA call :find_uv_python "%APPDATA%\uv\python"
if defined PYTHON_312 goto create_venv

echo No compatible local Python found. Preparing project-local Python 3.12...
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0tools\bootstrap_python.ps1"
if errorlevel 1 goto bootstrap_failed
call :select_python "%LOCAL_PYTHON%"
if not defined PYTHON_312 goto bootstrap_failed

:create_venv
echo Using Python: "%PYTHON_312%"
"%PYTHON_312%" -m venv .venv
if errorlevel 1 goto failed

:install_deps
"%VENV_PYTHON%" -c "%PYTHON_TEST%"
if errorlevel 1 goto invalid_venv
"%VENV_PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo Installation complete. Double-click start_webui.bat to open the console.
pause
exit /b 0

:select_python
if defined PYTHON_312 exit /b 0
if not exist "%~1" exit /b 1
"%~1" -c "%PYTHON_TEST%" >nul 2>&1
if errorlevel 1 exit /b 1
set "PYTHON_312=%~1"
exit /b 0

:find_uv_python
call :select_python "%~1\cpython-3.12-windows-x86_64-none\python.exe"
if defined PYTHON_312 exit /b 0
for /d %%D in ("%~1\cpython-3.12*-windows-*-none") do (
    call :select_python "%%~fD\python.exe"
    if defined PYTHON_312 exit /b 0
)
exit /b 1

:bootstrap_failed
echo ERROR: Could not prepare project-local Python 3.12. See the message above.
echo Connect to GitHub and retry, or run install.bat "C:\path\to\python.exe" with 64-bit Python 3.12.
echo https://www.python.org/downloads/windows/
pause
exit /b 1
:invalid_explicit
echo ERROR: The specified executable did not run as 64-bit Python 3.12.
pause
exit /b 1
:invalid_venv
echo ERROR: .venv does not use a working 64-bit Python 3.12.
echo Rename .venv to .venv-backup and run install.bat again.
pause
exit /b 1
:failed
echo ERROR: Installation failed. Check the message above and README.md.
pause
exit /b 1
