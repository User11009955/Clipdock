@echo off
setlocal
set "CLIPDOCK_DIR=%~dp0"

if not exist "%CLIPDOCK_DIR%start_clipdock.vbs" (
  echo [ERROR] start_clipdock.vbs not found next to this script.
  pause
  exit /b 1
)

set "CLIPDOCK_CREATE_DESKTOP=0"
choice /c YN /n /m "Also create a Desktop shortcut? [Y/N]: "
if not errorlevel 2 set "CLIPDOCK_CREATE_DESKTOP=1"

powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$root = $env:CLIPDOCK_DIR.TrimEnd('\');" ^
  "if ($root.Length -eq 2 -and $root[1] -eq ':') { $root += '\' };" ^
  "$vbs = Join-Path $root 'start_clipdock.vbs';" ^
  "$ico = Join-Path $root 'static\clipdock.ico';" ^
  "$wscript = Join-Path $env:SystemRoot 'System32\wscript.exe';" ^
  "$q = [char]34;" ^
  "$wsh = New-Object -ComObject WScript.Shell;" ^
  "$targets = @(Join-Path ([Environment]::GetFolderPath('Programs')) 'ClipDock.lnk');" ^
  "$desktop = [Environment]::GetFolderPath('DesktopDirectory');" ^
  "if ($env:CLIPDOCK_CREATE_DESKTOP -eq '1' -and $desktop) { $targets += Join-Path $desktop 'ClipDock.lnk' };" ^
  "foreach ($lnk in $targets) {" ^
  "  $sc = $wsh.CreateShortcut($lnk);" ^
  "  $sc.TargetPath = $wscript;" ^
  "  $sc.Arguments = '//B //NoLogo ' + $q + $vbs + $q;" ^
  "  $sc.WorkingDirectory = $root;" ^
  "  if (Test-Path -LiteralPath $ico) { $sc.IconLocation = $ico + ',0' };" ^
  "  $sc.Description = 'ClipDock - local media downloader';" ^
  "  $sc.Save();" ^
  "  Write-Host ('Created: ' + $lnk);" ^
  "};" ^
  "if (-not (Test-Path -LiteralPath $ico)) { Write-Host '[NOTE] static\clipdock.ico not found; default icon was used.' }"

if errorlevel 1 (
  echo [ERROR] Failed to create shortcut.
  pause
  exit /b 1
)

echo.
echo Done. You can pin ClipDock from the Start Menu to the taskbar.
pause
exit /b 0
