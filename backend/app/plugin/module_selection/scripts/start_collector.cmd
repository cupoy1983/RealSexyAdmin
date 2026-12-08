@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0..\..\..\.." || exit /b 1
set "COLLECTOR_PYTHON=%CD%\..\.agent\collector-venv\Scripts\python.exe"
if not exist "%COLLECTOR_PYTHON%" (
    echo Collector environment not found. Run install_collector.cmd first.
    pause
    exit /b 1
)
set "PYTHONPATH=%CD%\app\plugin"
set "PLAYWRIGHT_BROWSERS_PATH=%CD%\..\.agent\collector-browsers"
"%COLLECTOR_PYTHON%" -m module_selection.collection.launcher %*
set "COLLECTOR_EXIT=%ERRORLEVEL%"
echo.
echo Collector stopped. Exit code: %COLLECTOR_EXIT%
pause
exit /b %COLLECTOR_EXIT%
