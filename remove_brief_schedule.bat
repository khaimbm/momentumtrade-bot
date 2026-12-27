@echo off
rem Removes the weekday morning briefing that install_brief_schedule.bat created.
powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName 'MomentumBrief' -Confirm:$false; 'Morning briefing schedule removed.'"
pause