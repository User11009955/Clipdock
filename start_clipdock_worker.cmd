@echo off
setlocal
cd /d "%~dp0"
if not defined LOCALAPPDATA set "LOCALAPPDATA=%USERPROFILE%\AppData\Local"
set "CLIPDOCK_LOG_DIR=%LOCALAPPDATA%\ClipDock"
if not exist "%CLIPDOCK_LOG_DIR%" mkdir "%CLIPDOCK_LOG_DIR%" >nul 2>nul
if exist "%CLIPDOCK_LOG_DIR%\background.log" (
  for %%F in ("%CLIPDOCK_LOG_DIR%\background.log") do if %%~zF GTR 2097152 (
    if exist "%CLIPDOCK_LOG_DIR%\background.log.old" del /q "%CLIPDOCK_LOG_DIR%\background.log.old" >nul 2>nul
    move /y "%CLIPDOCK_LOG_DIR%\background.log" "%CLIPDOCK_LOG_DIR%\background.log.old" >nul 2>nul
  )
)
call :main >> "%CLIPDOCK_LOG_DIR%\background.log" 2>&1
exit /b %errorlevel%

:main
call :check_existing
if not errorlevel 1 exit /b 0
if not exist "venv\Scripts\python.exe" (
  call :create_venv
  if errorlevel 1 exit /b 1
)
if not exist "venv\Scripts\python.exe" exit /b 1
if not exist "bin\deno.exe" call :download_deno

if not defined CLIPDOCK_NO_UPDATE (
  call :check_ytdlp
)
if not defined CLIPDOCK_SAVE_DIR set "CLIPDOCK_SAVE_DIR=%USERPROFILE%\Downloads\ClipDock"
if not defined CLIPDOCK_MAX_WORKERS set "CLIPDOCK_MAX_WORKERS=4"
if not defined CLIPDOCK_AUTO_SHUTDOWN set "CLIPDOCK_AUTO_SHUTDOWN=1"
"venv\Scripts\python.exe" app.py
exit /b %errorlevel%

:check_existing
powershell -NoProfile -Command "try { $health = Invoke-RestMethod 'http://127.0.0.1:8899/api/health' -TimeoutSec 2; if ($health.status -eq 'ready') { exit 0 } } catch {}; exit 1" >nul 2>nul
exit /b %errorlevel%

:check_ytdlp
set "UPDATE_STAMP=%CLIPDOCK_LOG_DIR%\last_update"
if exist "%UPDATE_STAMP%" (
  powershell -NoProfile -Command "try { if (((Get-Date) - (Get-Item -LiteralPath $env:UPDATE_STAMP).LastWriteTime).TotalHours -lt 24) { exit 0 } } catch {}; exit 1" >nul 2>nul
  if not errorlevel 1 (
    echo yt-dlp update check skipped; already checked within 24 hours.
    exit /b 0
  )
)
echo Checking for yt-dlp updates...
"venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -U yt-dlp yt-dlp-ejs
if errorlevel 1 (
  echo [WARN] Failed to update yt-dlp packages. Continuing startup.
) else (
  echo yt-dlp and yt-dlp-ejs update check completed.
  type nul > "%UPDATE_STAMP%"
)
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
  exit /b 1
)
%PY_CMD% -m venv venv
if errorlevel 1 (
  echo Failed to create virtual environment.
  exit /b 1
)
echo Installing Python dependencies...
"venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo Failed to install Python dependencies.
  rmdir /s /q venv 2>nul
  exit /b 1
)
type nul > "%CLIPDOCK_LOG_DIR%\last_update"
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
