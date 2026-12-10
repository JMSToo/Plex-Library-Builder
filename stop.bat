@echo off
REM Stops Plex Library Builder running in the background.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*seedbox_picker.py*' } | ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null; Write-Host 'Stopped Plex Library Builder.' }"
echo It will start again next time Windows starts (or run start.bat).
pause
