@echo off
REM ---------------------------------------------------------------------------
REM OPTIONAL helper for Windows Task Scheduler. Nothing runs unless YOU create a task that calls this.
REM
REM Usage:   run_scheduled.bat <date> [extra options]
REM   <date>  yesterday | today | 2026-12-05 | 2026-12-03,2026-12-05 | 2026-12-01..2026-12-05   (UTC)
REM Examples:
REM   run_scheduled.bat yesterday --poc
REM   run_scheduled.bat yesterday --poc --no-paid      (never call Parallel.ai)
REM   run_scheduled.bat 2026-12-05 --poc               (a one-off run for an exact date)
REM
REM It runs the full sequence (collect -> process -> paid fallback if allowed -> process -> export)
REM and appends all messages to logs\scheduled_run.log. Output files go to the output folder.
REM ---------------------------------------------------------------------------
cd /d "%~dp0.."
if "%~1"=="" (
  echo ERROR: please give the date, for example: run_scheduled.bat yesterday --poc
  exit /b 2
)
set "DATESPEC=%~1"
shift
if not exist logs mkdir logs
echo ===== %DATE% %TIME% : run-all for %DATESPEC% %1 %2 %3 %4 %5 %6 %7 %8 >> "logs\scheduled_run.log"
".venv\Scripts\python.exe" main.py --run-all --date %DATESPEC% %1 %2 %3 %4 %5 %6 %7 %8 >> "logs\scheduled_run.log" 2>&1
set "CODE=%ERRORLEVEL%"
echo ===== finished with exit code %CODE% >> "logs\scheduled_run.log"
exit /b %CODE%
