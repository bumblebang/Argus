@echo off
chcp 65001 >nul
REM Investment map collection (no AI calls, no orders). Usage: run_flow.bat news | daily
REM Re-register: register_flow.ps1
setlocal
cd /d "%~dp0\.."
if not exist logs mkdir logs
set "PYTHONIOENCODING=utf-8"
set "JOB=%~1"
if "%JOB%"=="" set "JOB=daily"

set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [run_flow] venv missing>> logs\flow_%JOB%.run.log
    endlocal & exit /b 1
)
REM Details go to logs\flow.log; this file keeps only the last run (crash traces included).
echo ===== run %date% %time% =====> logs\flow_%JOB%.run.log
"%PY%" scripts\flow_collect.py %JOB% >> logs\flow_%JOB%.run.log 2>&1
endlocal & exit /b %ERRORLEVEL%
