@echo off
chcp 65001 >nul
REM 0-F weekly report: sleeve rebuild -> signal registry -> value basket -> brain A/B -> no-progress shadow -> exit tracking -> weekly_report.md + ntfy.
REM Re-register: register_weekly_report.ps1
setlocal EnableDelayedExpansion
cd /d "%~dp0\.."
if not exist logs mkdir logs
set "PYTHONIOENCODING=utf-8"
set "ERR=0"

set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [run_weekly_report] venv missing>> logs\weekly_report.run.log
    endlocal & exit /b 1
)

echo.>> logs\weekly_report.run.log
echo ===== run %date% %time% =====>> logs\weekly_report.run.log

REM Rebuild sleeves through this week (fetches transactions). Report still runs on failure.
"%PY%" scripts\nav_backfill.py --sleeves --apply >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [nav_backfill] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\signal_registry.py >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [signal_registry] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\value_basket.py --refresh >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [value_basket] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\brain_ab.py >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [brain_ab] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\value_noprog.py --refresh >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [value_noprog] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\value_exits.py --refresh >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [value_exits] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

"%PY%" scripts\weekly_report.py >> logs\weekly_report.run.log 2>&1
if errorlevel 1 (
  echo [weekly_report] FAIL>> logs\weekly_report.run.log
  set "ERR=1"
)

if "!ERR!"=="1" (
  echo [run_weekly_report] done with errors>> logs\weekly_report.run.log
  endlocal & exit /b 1
)
echo [run_weekly_report] OK>> logs\weekly_report.run.log
endlocal & exit /b 0
