@echo off
REM Plex Library Builder - double-click to start. The first run installs what it needs
REM and opens a setup page in your browser.
cd /d "%~dp0"
title Plex Library Builder

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3"
if not defined PY where python >nul 2>nul && python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PY=python"
if not defined PY (
  echo Plex Library Builder needs Python 3, which isn't installed on this PC yet.
  choice /m "Install Python now (free, from python.org via Windows Package Manager)"
  if errorlevel 2 (
    echo Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH", then run start.bat again.
    pause & exit /b 1
  )
  winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
  if exist "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" (
    set "PY="%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3"
  ) else (
    echo.
    echo Python should be installed now. Close this window and double-click start.bat again.
    echo If it still says Python is missing, install it from https://www.python.org/downloads/
    pause & exit /b 1
  )
)

if not exist .venv (
  echo First run: setting things up, this takes a minute...
  %PY% -m venv .venv || (pause & exit /b 1)
  .venv\Scripts\python -m pip install --quiet --upgrade pip
)
:run
.venv\Scripts\python -m pip install --quiet --disable-pip-version-check -r requirements.txt
REM YouTube changes often, so keep the downloader current
.venv\Scripts\python -m pip install --quiet --disable-pip-version-check --upgrade "yt-dlp[default]"
.venv\Scripts\python seedbox_picker.py %*
if %errorlevel%==3 (
  echo.
  echo Starting with the new settings / version...
  goto run
)
pause
