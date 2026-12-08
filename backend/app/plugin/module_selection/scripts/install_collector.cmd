@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0..\..\..\.." || exit /b 1
if exist "..\.agent\collector-venv\Scripts\python.exe" goto dependencies
uv --cache-dir "..\.agent\uv-cache" venv "..\.agent\collector-venv" --python ".venv\Scripts\python.exe"
if errorlevel 1 goto failed
:dependencies
uv --cache-dir "..\.agent\uv-cache" pip install --python "..\.agent\collector-venv\Scripts\python.exe" -r "app\plugin\module_selection\deploy\requirements.txt"
if errorlevel 1 goto failed
set "PLAYWRIGHT_BROWSERS_PATH=%CD%\..\.agent\collector-browsers"
"..\.agent\collector-venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 goto failed
echo Collector environment installed. Run start_collector.cmd.
pause
exit /b 0
:failed
echo Installation failed. Review the message above and retry.
pause
exit /b 1
