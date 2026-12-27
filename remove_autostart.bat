@echo off
rem Removes the nightly auto-start that install_autostart.bat created.
powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName 'MomentumBot' -Confirm:$false; 'Auto-start removed.'"
pause
