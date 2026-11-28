@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if errorlevel 1 goto failed
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if exist ".venv\Scripts\python.exe" goto install_deps
py -3.12 -c "import sys; assert sys.version_info[:2] == (3, 12)" >nul 2>&1
if errorlevel 1 goto python_fallback
py -3.12 -m venv .venv
if errorlevel 1 goto failed
goto install_deps
:python_fallback
python -c "import sys; assert sys.version_info[:2] == (3, 12)" >nul 2>&1
if errorlevel 1 goto missing_python
python -m venv .venv
if errorlevel 1 goto failed
:install_deps
".venv\Scripts\python.exe" -c "import sys; assert sys.version_info[:2] == (3, 12), 'Python 3.12 is required'"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo Installation complete. Double-click start_webui.bat to open the console.
pause
exit /b 0
:missing_python
echo ERROR: Install 64-bit Python 3.12 from https://www.python.org/downloads/ first.
echo Python 3.13 and newer are not supported by the OCR dependency in this release.
pause
exit /b 1
:failed
echo ERROR: Installation failed. Check the message above and README.md.
pause
exit /b 1
