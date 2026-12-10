@echo off
REM Manual updater: downloads the latest Plex Library Builder files using Windows' own HTTPS.
cd /d "%~dp0"
powershell -NoProfile -Command "foreach($f in 'seedbox_picker.py','webget.py','requirements.txt','VERSION','README.md','config.example.json','stop.bat'){ Invoke-WebRequest -UseBasicParsing \"https://raw.githubusercontent.com/JMSToo/Plex-Library-Builder/main/$f\" -OutFile \"$f.new\"; Move-Item -Force \"$f.new\" $f }; Write-Host 'Updated. Close the app window and run start.bat.'"
pause
