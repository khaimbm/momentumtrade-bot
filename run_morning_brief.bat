@echo off
rem Morning briefing (read-only, never trades). Best 8:45-9:15 AM ET = 9:45-10:15 PM Malaysia time in winter.
rem Start Moomoo OpenD first for live pre-market prices (without it the delayed SIP / Yahoo prices are used).
rem "run_morning_brief.bat auto" = the Task Scheduler run (install_brief_schedule.bat): it goes on only 25-60 min
rem before a US session opens today, else it closes at once.
cd /d "%~dp0"
if "%ALPACA_API_KEY%"=="" (
  echo ALPACA_API_KEY is not set. Add it under "Edit environment variables for your account", then try again.
  pause
  exit /b 1
)
if /i "%~1"=="auto" set BRIEF_SCHEDULED=1
uv run --python 3.12 --with requests --with moomoo-api morning_brief.py
if errorlevel 3 if not errorlevel 4 exit /b 0
echo.
pause