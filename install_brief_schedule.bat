@echo off
rem Runs the morning briefing by itself Monday to Friday. Two times (8:50 PM and 9:50 PM Malaysia time) so it works
rem in US summer and winter time; the briefing itself skips the run that is not 25-60 min before the US open, and
rem skips US holidays. The window stays open with the briefing until you close it (closed for you after 2 hours).
rem Read-only: it never trades. Undo with remove_brief_schedule.bat.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_morning_brief.bat' -Argument 'auto' -WorkingDirectory '%~dp0';" ^
  "$d = 'Monday','Tuesday','Wednesday','Thursday','Friday';" ^
  "$t = @((New-ScheduledTaskTrigger -Weekly -DaysOfWeek $d -At 8:50PM), (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $d -At 9:50PM));" ^
  "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew;" ^
  "Register-ScheduledTask -TaskName 'MomentumBrief' -Action $a -Trigger $t -Settings $s -Description 'Morning briefing (read-only), weekdays 8:50 / 9:50 PM MYT' -Force | Out-Null;" ^
  "Get-ScheduledTask -TaskName 'MomentumBrief' | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime | Format-List"
echo.
echo Done. The PC must be on and you must be signed in. Start Moomoo OpenD before then for live pre-market prices.
pause