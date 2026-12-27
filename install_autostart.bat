@echo off
rem Starts "run_bot.bat auto" Monday to Friday from 9:15 PM (Malaysia time), and tries again every 15 minutes
rem until 4:15 AM, so a missed start, a late boot or a crashed bot is picked up within 15 minutes.
rem If the bot is already running (port 8000 busy) a retry exits at once. run_bot.bat also starts Moomoo OpenD.
rem 9:15 PM works all year: the US open is 10:30 PM Malaysia time in winter and 9:30 PM from March to early November.
rem The bot itself waits for Alpaca's market clock, so starting early is harmless. Undo with remove_autostart.bat.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_bot.bat' -Argument 'auto' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 9:15PM;" ^
  "$t.Repetition = (New-ScheduledTaskTrigger -Once -At 9:15PM -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Hours 7)).Repetition;" ^
  "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 9) -MultipleInstances IgnoreNew;" ^
  "Register-ScheduledTask -TaskName 'MomentumBot' -Action $a -Trigger $t -Settings $s -Description 'Momentum bot (paper), weekdays from 9:15 PM, retry every 15 min to 4:15 AM; also starts Moomoo OpenD' -Force | Out-Null;" ^
  "$k = Get-ScheduledTask -TaskName 'MomentumBot'; $k.Triggers[0].Repetition.StopAtDurationEnd = $false; $k | Set-ScheduledTask | Out-Null;" ^
  "Get-ScheduledTask -TaskName 'MomentumBot' | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-List"
echo.
echo Done. The PC must be on (or asleep, not shut down) and you must be signed in.
echo Each start is written to autostart.log in this folder.
pause
