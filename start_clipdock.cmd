@echo off
title ClipDock
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" (
  echo Virtual environment not found in %~dp0venv
  pause
  exit /b 1
)
if not defined CLIPDOCK_NO_UPDATE (
  echo Checking yt-dlp updates...
  "venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U yt-dlp yt-dlp-ejs
)
if not defined CLIPDOCK_SAVE_DIR set "CLIPDOCK_SAVE_DIR=%USERPROFILE%\Downloads\ClipDock"
if not defined CLIPDOCK_MAX_WORKERS set "CLIPDOCK_MAX_WORKERS=4"
set "EDGE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE%" set "EDGE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if exist "%EDGE%" (
  start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process '%EDGE%' 'http://localhost:8899'"
) else (
  start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://localhost:8899'"
)
"venv\Scripts\python.exe" app.py
pause
