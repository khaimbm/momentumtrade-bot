@echo off
rem One click: build the Excel report from the bot's logs and copy the raw data into reports\data\<date>.
rem Read-only for the bot: safe to run while the bot is running.
cd /d "%~dp0"
title Momentum bot - making the report
uv run --python 3.12 --with openpyxl --with tzdata make_report.py
if errorlevel 1 (
  echo.
  echo The report could not be made. See the message above.
  pause
  exit /b 1
)
start "" "%~dp0reports"