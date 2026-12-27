@echo off
rem One click: start Moomoo OpenD (if it is not running), then the momentum bot, and open its dashboard.
rem "run_bot.bat auto" = started by Task Scheduler: no pause at the end, quiet exit if the bot already runs.
cd /d "%~dp0"
title Momentum bot - close this window or press Ctrl+C to stop
set "MODE=%~1"
set "OPEND=%APPDATA%\moomoo_OpenD\moomoo_OpenD.exe"
echo [%date% %time%] run_bot.bat start (mode: %MODE%)>> "%~dp0autostart.log"

if "%ALPACA_API_KEY%"=="" (
  echo ALPACA_API_KEY is not set. Add it under "Edit environment variables for your account", then try again.
  echo [%date% %time%] STOP: ALPACA_API_KEY not set>> "%~dp0autostart.log"
  if /i not "%MODE%"=="auto" pause
  exit /b 1
)

rem Bot already running (dashboard port 8000 in use)? Then do nothing.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
  echo The bot is already running: http://127.0.0.1:8000
  echo [%date% %time%] bot already running, nothing to do>> "%~dp0autostart.log"
  if /i not "%MODE%"=="auto" pause
  exit /b 0
)

rem Start Moomoo OpenD if it is not running, then wait (max 2 min) for its API port 11111.
tasklist /fi "imagename eq moomoo_OpenD.exe" | find /i "moomoo_OpenD.exe" >nul
if errorlevel 1 (
  if exist "%OPEND%" (
    echo Starting Moomoo OpenD...
    echo [%date% %time%] starting OpenD>> "%~dp0autostart.log"
    start "" /d "%APPDATA%\moomoo_OpenD" "%OPEND%"
  ) else (
    echo Moomoo OpenD not found at %OPEND%: the bot will use Alpaca data instead.
    echo [%date% %time%] OpenD exe not found>> "%~dp0autostart.log"
  )
)
powershell -NoProfile -Command "for ($i=0; $i -lt 60; $i++) { if (Get-NetTCPConnection -LocalPort 11111 -State Listen -ErrorAction SilentlyContinue) { exit 0 }; Start-Sleep 2 }; exit 1"
if %errorlevel%==0 (
  echo [%date% %time%] OpenD port 11111 ready>> "%~dp0autostart.log"
  rem give OpenD a few seconds to finish logging in
  timeout /t 10 /nobreak >nul
) else (
  echo OpenD did not open port 11111 in 2 minutes: the bot will use Alpaca data until it does.
  echo [%date% %time%] WARNING: OpenD port 11111 not ready after 2 min>> "%~dp0autostart.log"
)

rem open the dashboard a few seconds after the bot starts
start "" /min cmd /c "timeout /t 8 /nobreak >nul & start http://127.0.0.1:8000"
echo [%date% %time%] starting bot>> "%~dp0autostart.log"
uv run --python 3.12 --with requests --with yfinance --with moomoo-api momentum_bot.py
echo [%date% %time%] bot stopped (exit code %errorlevel%)>> "%~dp0autostart.log"
echo.
echo The bot has stopped.
if /i not "%MODE%"=="auto" pause
