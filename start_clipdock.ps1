$ErrorActionPreference = 'Stop'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$workerPath = Join-Path $scriptDir 'start_clipdock_worker.cmd'
$appUrl = 'http://127.0.0.1:8899'
$healthUrl = "$appUrl/api/health"
$logDir = Join-Path $env:LOCALAPPDATA 'ClipDock'
$logPath = Join-Path $logDir 'launcher.log'

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Rotate-LogIfNeeded {
    param([string]$Path, [long]$MaxBytes = 2MB)
    try {
        if ((Test-Path -LiteralPath $Path) -and ((Get-Item -LiteralPath $Path).Length -gt $MaxBytes)) {
            $oldPath = "$Path.old"
            if (Test-Path -LiteralPath $oldPath) {
                Remove-Item -LiteralPath $oldPath -Force -ErrorAction SilentlyContinue
            }
            Move-Item -LiteralPath $Path -Destination $oldPath -Force -ErrorAction SilentlyContinue
        }
    } catch {}
}

Rotate-LogIfNeeded -Path $logPath

function Write-LauncherLog {
    param([string]$Message)
    try {
        Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format s) $Message" -Encoding UTF8
    } catch {}
}

function Get-ClipDockStatus {
    try {
        $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
        return [string]$health.status
    } catch {
        return ''
    }
}

function Open-ClipDock {
    $browser = $env:CLIPDOCK_BROWSER
    if ($browser) {
        try {
            Start-Process -FilePath $browser -ArgumentList $appUrl -ErrorAction Stop
        } catch {
            Write-LauncherLog "Could not open CLIPDOCK_BROWSER '$browser': $($_.Exception.Message). Using default browser."
            $browser = ''
        }
    }
    if (-not $browser) {
        try {
            Start-Process -FilePath $appUrl -ErrorAction Stop
        } catch {
            Write-LauncherLog "Could not open default browser: $($_.Exception.Message)"
            return
        }
    }
    Write-LauncherLog 'Opened ClipDock in the browser.'
}

function Show-StartupError {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "ClipDock could not start. See the launch logs in:`n$logDir",
            'ClipDock',
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    } catch {}
}

$mutex = [System.Threading.Mutex]::new($false, 'Local\ClipDock-Startup')
$lockHeld = $false
try {
    try {
        $lockHeld = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $lockHeld = $true
    }

    for ($i = 0; -not $lockHeld -and $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try {
            $lockHeld = $mutex.WaitOne(0)
        } catch [System.Threading.AbandonedMutexException] {
            $lockHeld = $true
        }
    }
    if (-not $lockHeld) {
        Write-LauncherLog 'Another ClipDock startup is still in progress.'
        return
    }

    $status = Get-ClipDockStatus
    if ($status -eq 'ready') {
        Open-ClipDock
        return
    }
    if ($status -eq 'stopping') {
        for ($i = 0; $i -lt 45; $i++) {
            Start-Sleep -Seconds 1
            $status = Get-ClipDockStatus
            if ($status -eq 'ready') {
                Open-ClipDock
                return
            }
            if (-not $status) { break }
        }
        if ($status) {
            Write-LauncherLog 'The previous ClipDock server did not stop in time.'
            Show-StartupError
            return
        }
    }

    Write-LauncherLog 'Starting the ClipDock server in the background.'
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $env:ComSpec
    $startInfo.Arguments = '/d /c ""' + $workerPath + '""'
    $startInfo.WorkingDirectory = $scriptDir
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
    $worker = [System.Diagnostics.Process]::Start($startInfo)
    if (-not $worker) {
        throw 'Could not start the background worker.'
    }

    $workerTimer = [System.Diagnostics.Stopwatch]::StartNew()
    while (-not $worker.HasExited) {
        $status = Get-ClipDockStatus
        if ($status -eq 'ready') {
            Open-ClipDock
            return
        }
        if ($workerTimer.Elapsed.TotalSeconds -ge 180) {
            Write-LauncherLog 'The background worker did not become ready within 180 seconds.'
            try {
                & taskkill.exe /PID $worker.Id /T /F *> $null
            } catch {}
            Show-StartupError
            return
        }
        Start-Sleep -Seconds 1
    }

    $status = Get-ClipDockStatus
    if ($status -eq 'ready') {
        Open-ClipDock
        return
    }
    Write-LauncherLog "The background worker exited with code $($worker.ExitCode) before the server became ready."
    Show-StartupError
} catch {
    Write-LauncherLog "Launcher error: $($_.Exception.Message)"
    Show-StartupError
} finally {
    if ($lockHeld) {
        try { $mutex.ReleaseMutex() } catch {}
    }
    $mutex.Dispose()
}
