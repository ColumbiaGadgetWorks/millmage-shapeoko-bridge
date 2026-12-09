<#
.SYNOPSIS
  Set up "send to gSender" on this Windows PC (for MillMage or any G-code file).

.DESCRIPTION
  - writes gsender_send.ini (gSender's Remote Mode address) next to this script
  - creates the outbox folder (%USERPROFILE%\gSender Outbox)
  - adds "gSender" to Explorer's right-click Send to menu
  - adds a Startup shortcut that runs the outbox watcher at login, and starts it now

  Run again to change the address. Use -Uninstall to remove the shortcuts and stop the watcher.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install-windows.ps1 -GsenderUrl http://192.168.1.50:8000
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install-windows.ps1 -Uninstall
#>
param(
    [string]$GsenderUrl,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

$here      = Split-Path -Parent $MyInvocation.MyCommand.Path
$script    = Join-Path $here 'gsender_send.py'
$config    = Join-Path $here 'gsender_send.ini'
$logFile   = Join-Path $here 'gsender_send.log'
$outbox    = Join-Path $env:USERPROFILE 'gSender Outbox'
$sendToLnk = Join-Path $env:APPDATA 'Microsoft\Windows\SendTo\gSender.lnk'
$startLnk  = Join-Path ([Environment]::GetFolderPath('Startup')) 'gSender Outbox Watcher.lnk'

function Stop-Watcher {
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*gsender_send.py*' -and $_.CommandLine -like '*--watch*' }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        # Wait until it has really exited, so it no longer holds the outbox lock.
        Wait-Process -Id $p.ProcessId -Timeout 10 -ErrorAction SilentlyContinue
        Write-Host "Stopped watcher (process $($p.ProcessId))"
    }
    return @($procs).Count
}

function New-Shortcut([string]$Path, [string]$Target, [string]$Arguments, [string]$Description) {
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut($Path)
    $lnk.TargetPath = $Target
    $lnk.Arguments = $Arguments
    $lnk.WorkingDirectory = $here
    $lnk.Description = $Description
    $lnk.Save()
}

if ($Uninstall) {
    foreach ($l in @($sendToLnk, $startLnk)) {
        if (Test-Path -LiteralPath $l) {
            Remove-Item -LiteralPath $l -Force
            Write-Host "Removed $l"
        } else {
            Write-Host "Not there: $l"
        }
    }
    if ((Stop-Watcher) -eq 0) { Write-Host 'No watcher was running.' }
    Write-Host "Kept: $config, the outbox folder $outbox and the log."
    exit 0
}

if (-not (Test-Path -LiteralPath $script)) { throw "gsender_send.py not found next to this script ($here)." }
if (-not (Test-Path -LiteralPath (Join-Path $here 'cc2gsender.py'))) { throw "cc2gsender.py not found in $here." }

# Prefer the Python launcher (pyw.exe): it keeps working when one Python version is
# uninstalled or upgraded. Fall back to the first pythonw.exe on PATH.
$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if (-not $pyw) { $pyw = Get-Command pythonw.exe -ErrorAction SilentlyContinue }
if (-not $pyw) { throw 'Neither pyw.exe nor pythonw.exe found. Install Python 3 from python.org.' }
$pythonw = $pyw.Source
Write-Host "Using $pythonw"

# --- gSender address ---------------------------------------------------------
$old = ''
$oldOutbox = ''
if (Test-Path -LiteralPath $config) {
    $m = Select-String -LiteralPath $config -Pattern '^\s*url\s*=\s*(.+)$' | Select-Object -First 1
    if ($m) { $old = $m.Matches[0].Groups[1].Value.Trim() }
    $m = Select-String -LiteralPath $config -Pattern '^\s*outbox\s*=\s*(.+)$' | Select-Object -First 1
    if ($m) { $oldOutbox = $m.Matches[0].Groups[1].Value.Trim() }
}
if ($oldOutbox) { $outbox = $oldOutbox }
if (-not $GsenderUrl) {
    $prompt = "gSender Remote Mode address, e.g. http://192.168.1.50:8000"
    if ($old) { $prompt += " [$old]" }
    $GsenderUrl = Read-Host $prompt
    if (-not $GsenderUrl) { $GsenderUrl = $old }
}
$GsenderUrl = $GsenderUrl.Trim().TrimEnd('/')
if (-not $GsenderUrl) { throw 'No gSender address given.' }
if ($GsenderUrl -notmatch '^[a-zA-Z]+://') { $GsenderUrl = "http://$GsenderUrl" }

$ini = @(
    '; Settings for gsender_send.py. Written by install-windows.ps1.',
    '[gsender]',
    "url = $GsenderUrl"
)
if ($oldOutbox) { $ini += "outbox = $oldOutbox" } else { $ini += '; outbox = C:\path\to\another\folder' }
Set-Content -LiteralPath $config -Value $ini -Encoding ASCII
Write-Host "Wrote $config (url = $GsenderUrl)"

# --- outbox ------------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $outbox | Out-Null
Write-Host "Outbox folder: $outbox"

# --- shortcuts ---------------------------------------------------------------
New-Shortcut $sendToLnk $pythonw "`"$script`"" 'Send G-code to gSender'
Write-Host "Added Send to -> gSender ($sendToLnk)"

New-Shortcut $startLnk $pythonw "`"$script`" --watch" 'Upload files saved to the gSender Outbox'
Write-Host "Added login shortcut ($startLnk)"

# --- (re)start the watcher -----------------------------------------------------
Stop-Watcher | Out-Null
Start-Process -FilePath $pythonw -ArgumentList "`"$script`" --watch" -WorkingDirectory $here
Write-Host 'Started the outbox watcher.'
Write-Host ''
Write-Host "Done. In MillMage, use Save GCode into: $outbox"
Write-Host "Log: $logFile"
