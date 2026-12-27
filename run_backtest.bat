@echo off
rem One click: run a backtest. Press Enter at each question to use the value in [brackets].
cd /d "%~dp0"
title Momentum backtest
set "DAYS=" & set "STRAT=" & set "BT_SLIP=" & set "BT_SET=" & set "BT_SESSION=" & set "BT_FEED="
set /p DAYS=Days to test [60]:
if "%DAYS%"=="" set DAYS=60
set /p STRAT=Strategy: all, dip, flag, ema or halt [all]:
if "%STRAT%"=="" set STRAT=all
set /p BT_SESSION=Session: regular, or pre (pre-market 8:00-9:15 ET) [regular]:
if /i "%BT_SESSION%"=="regular" set "BT_SESSION="
set /p BT_SLIP=Slippage in %% [0.2; pre-market 0.5]:
if "%BT_SLIP%"=="" if not defined BT_SESSION set BT_SLIP=0.2
set /p BT_SET=Setting overrides, e.g. MIN_STOP_PCT=0 [none]:
echo.
set "SLIPTXT=%BT_SLIP%%%"
if not defined BT_SLIP set "SLIPTXT=0.5%% (pre-market default)"
set "SESSTXT=regular"
if defined BT_SESSION set "SESSTXT=%BT_SESSION%-market"
echo Running %DAYS% days, strategy %STRAT%, %SESSTXT% session, slippage %SLIPTXT%, full-market SIP data ...
echo.
uv run --python 3.12 --with requests backtest_momentum.py %DAYS% %STRAT%
echo.
echo Every trade is in backtest_trades.csv in this folder.
pause
