@echo off
REM Seedbox Picker - double-click to start. First run installs what it needs.
cd /d "%~dp0"
where py >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH". & pause & exit /b 1)
if not exist .venv (
  echo First run: setting things up...
  py -3 -m venv .venv || (pause & exit /b 1)
  .venv\Scripts\python -m pip install --quiet --upgrade pip
)
if not exist config.json (
  copy config.example.json config.json >nul
  echo Created config.json. Check it, save it, then run start.bat again.
  notepad config.json
  pause
  exit /b 0
)
:run
.venv\Scripts\python -m pip install --quiet --disable-pip-version-check -r requirements.txt
.venv\Scripts\python seedbox_picker.py %*
if %errorlevel%==3 (
  echo.
  echo Restarting with the new version...
  goto run
)
pause
