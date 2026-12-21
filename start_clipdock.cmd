@echo off
title ClipDock
setlocal
cd /d "%~dp0"

if not exist "venv\Scripts\python.exe" call :create_venv
if not exist "venv\Scripts\python.exe" exit /b 1
if not exist "bin\deno.exe" call :download_deno

if not defined CLIPDOCK_NO_UPDATE (
  call :check_ytdlp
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
exit /b 0

:check_ytdlp
echo Checking yt-dlp updates...
set "YTDLP_CHECK=%TEMP%\clipdock-ytdlp-%RANDOM%.txt"
"venv\Scripts\python.exe" -m pip list --outdated --format=columns --disable-pip-version-check > "%YTDLP_CHECK%"
if errorlevel 1 (
  echo Could not check for updates. Trying to update anyway.
  goto :update_ytdlp
)
findstr /i /r /c:"^yt-dlp[ ]" /c:"^yt-dlp-ejs[ ]" "%YTDLP_CHECK%" >nul
if errorlevel 1 (
  echo yt-dlp and yt-dlp-ejs are already up to date.
  del /q "%YTDLP_CHECK%" 2>nul
  exit /b 0
)
echo Updates found. Updating yt-dlp and yt-dlp-ejs. Please wait...

:update_ytdlp
"venv\Scripts\python.exe" -m pip install --disable-pip-version-check -U yt-dlp yt-dlp-ejs
if errorlevel 1 echo [WARN] Failed to update yt-dlp packages. Continuing startup.
if defined YTDLP_CHECK del /q "%YTDLP_CHECK%" 2>nul
exit /b 0

:create_venv
echo Virtual environment not found, creating...
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul && set "PY_CMD=python"
)
if not defined PY_CMD (
  echo Python not found. Install Python 3.11+ and run again.
  pause
  exit /b 1
)
%PY_CMD% -m venv venv
if errorlevel 1 (
  echo Failed to create virtual environment.
  pause
  exit /b 1
)
echo Installing Python dependencies...
"venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo Failed to install Python dependencies.
  pause
  exit /b 1
)
exit /b 0

:download_deno
echo Deno not found, downloading latest release...
if not exist "bin" mkdir "bin"
set "DENO_ZIP=%TEMP%\clipdock-deno.zip"
set "DENO_DIR=%TEMP%\clipdock-deno"
curl.exe -fsSL --retry 3 -o "%DENO_ZIP%" "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"
if errorlevel 1 goto :deno_failed
if exist "%DENO_DIR%" rmdir /s /q "%DENO_DIR%"
mkdir "%DENO_DIR%"
tar.exe -xf "%DENO_ZIP%" -C "%DENO_DIR%"
if errorlevel 1 goto :deno_failed
if not exist "%DENO_DIR%\deno.exe" goto :deno_failed
copy /y "%DENO_DIR%\deno.exe" "bin\deno.exe" >nul
if errorlevel 1 goto :deno_failed
del /q "%DENO_ZIP%" 2>nul
rmdir /s /q "%DENO_DIR%" 2>nul
echo Deno installed: bin\deno.exe
exit /b 0

:deno_failed
echo [WARN] Failed to download Deno. YouTube may miss some formats.
if exist "bin\deno.exe" del /q "bin\deno.exe"
if exist "%DENO_ZIP%" del /q "%DENO_ZIP%"
if exist "%DENO_DIR%" rmdir /s /q "%DENO_DIR%"
exit /b 0
