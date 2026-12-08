<#
  sync-signals.ps1 - copy the engine's signal log from your server to this Windows laptop.

  ONE-TIME SETUP
    1. Edit the 3 settings below (server IP, path to your SSH key, output folder).
    2. Open PowerShell in this folder and run:
           powershell -ExecutionPolicy Bypass -File .\sync-signals.ps1
       -> you should see "Synced -> ...\signals.txt" with the file location.
    3. Make it automatic (every 5 minutes, also after reboot):
           powershell -ExecutionPolicy Bypass -File .\sync-signals.ps1 -Install
       To stop the automatic sync:
           powershell -ExecutionPolicy Bypass -File .\sync-signals.ps1 -Uninstall

  Result: <OutDir>\signals.txt (readable report) and signals.csv (open in Excel).
  The copy only updates while the laptop is on; the server keeps recording 24/7,
  so the next sync after you power on catches up with everything.
#>
param(
    [switch]$Install,
    [switch]$Uninstall,
    [int]$EveryMinutes = 5
)

# ============================ EDIT THESE ===================================
$ServerIP = "YOUR.PUBLIC.IP"                                   # Oracle server public IP
$KeyPath  = "$HOME\Downloads\ssh-key-2026-12-08.key"            # the private key Oracle gave you
$OutDir   = Join-Path ([Environment]::GetFolderPath('MyDocuments')) "twt-signals"
# ===========================================================================
$User      = "ubuntu"                 # default user on Oracle Ubuntu images
$RemoteDir = "twt-engine/data"        # relative to the server user's home folder
$TaskName  = "twt-engine signal sync"

$ErrorActionPreference = "Stop"
$ScriptPath = $MyInvocation.MyCommand.Path

function Write-Log([string]$msg) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path (Join-Path $OutDir "sync.log") -Value $line
    Write-Host $line
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Automatic sync removed."
    exit 0
}

if ($ServerIP -eq "YOUR.PUBLIC.IP") {
    Write-Host "Please edit `$ServerIP (and `$KeyPath) at the top of $ScriptPath first." -ForegroundColor Yellow
    exit 1
}
if (-not (Test-Path $KeyPath)) {
    Write-Host "SSH key not found: $KeyPath  - fix `$KeyPath at the top of the script." -ForegroundColor Yellow
    exit 1
}
if (-not (Get-Command scp -ErrorAction SilentlyContinue)) {
    Write-Host "scp not found. Install it: Settings > System > Optional features > Add 'OpenSSH Client'." -ForegroundColor Yellow
    exit 1
}

if ($Install) {
    # Windows OpenSSH refuses keys that other users can read; lock it to this user.
    icacls $KeyPath /inheritance:r /grant:r "$($env:USERNAME):(R)" | Out-Null

    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ScriptPath`""
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 4)
    try {
        # S4U = runs in the background with no flashing window, no password needed.
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
            -Settings $settings -Principal $principal -Force | Out-Null
    } catch {
        # Fallback: runs only while you're logged in (a console may flash briefly).
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
            -Settings $settings -Force | Out-Null
    }
    Write-Host "Automatic sync installed: every $EveryMinutes min -> $OutDir" -ForegroundColor Green
    # fall through and do a first sync right now
}

# ------------------------------- sync ---------------------------------------
# Windows PowerShell 5.1 turns a native command's stderr into terminating errors
# under "Stop"; scp's exit code is checked explicitly instead.
$ErrorActionPreference = "Continue"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$tmp = Join-Path $OutDir ".incoming"
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
$ok = $true
foreach ($name in @("signals.txt", "signals.csv")) {
    $remote = "{0}@{1}:{2}/{3}" -f $User, $ServerIP, $RemoteDir, $name
    & scp -q -i $KeyPath -o BatchMode=yes -o ConnectTimeout=20 `
        -o StrictHostKeyChecking=accept-new $remote (Join-Path $tmp $name) 2>$null
    if ($LASTEXITCODE -eq 0) {
        # Replace only after a complete download, so the file is never half-written.
        Move-Item -Force (Join-Path $tmp $name) (Join-Path $OutDir $name)
    } else {
        $ok = $false
        Write-Log "FAILED to download $name (server off, wrong IP/key, or no signals yet)"
    }
}
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
if ($ok) { Write-Log "Synced -> $(Join-Path $OutDir 'signals.txt')" }
