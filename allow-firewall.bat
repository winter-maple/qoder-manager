@echo off
setlocal
rem ===========================================================
rem  Allow the proxy through Windows Firewall (LAN mode).
rem
rem  Run this ONCE as administrator if other devices cannot
rem  connect. It asks for elevation itself.
rem ===========================================================

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8790"
set "QD_FW_PORT=%PORT%"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$raw = ([string]$env:QD_FW_PORT).Trim(); $p = 0; if ($raw -notmatch '^[0-9]+$' -or -not [int]::TryParse($raw, [ref]$p) -or $p -lt 1 -or $p -gt 65535) { Write-Host '[ERROR] Invalid TCP port (must be 1..65535).'; exit 2 }; exit 0"
if errorlevel 1 (
  if not "%QD_NO_PAUSE%"=="1" pause
  exit /b 1
)

echo Requesting administrator rights to add a firewall rule
echo for TCP port %PORT% ...
echo.
echo (A User Account Control prompt will appear - choose Yes)
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command "$raw = ([string]$env:QD_FW_PORT).Trim(); $port = 0; if ($raw -notmatch '^[0-9]+$' -or -not [int]::TryParse($raw, [ref]$port) -or $port -lt 1 -or $port -gt 65535) { exit 2 }; $ruleName = 'Qoder proxy (TCP ' + $port + ')'; & netsh advfirewall firewall show rule name=$ruleName *> $null; if ($LASTEXITCODE -eq 0) { Write-Host ('[INFO] Firewall rule already exists: ' + $ruleName); exit 0 }; $q = [char]34; $argStr = 'advfirewall firewall add rule name=' + $q + 'Qoder proxy (TCP ' + $port + ')' + $q + ' dir=in action=allow protocol=TCP localport=' + $port + ' profile=private'; try { $proc = Start-Process -Verb RunAs -Wait -PassThru -FilePath 'netsh' -ArgumentList $argStr; if (-not $proc) { exit 1 }; exit $proc.ExitCode } catch { Write-Host ('[ERROR] Elevation or netsh failed: ' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
  echo.
  echo [ERROR] Failed to add firewall rule for TCP port %PORT%.
  if not "%QD_NO_PAUSE%"=="1" pause
  exit /b 1
)

echo.
echo Done. The firewall rule was added; other devices should now reach
echo http://<this-pc-ip>:%PORT%/
echo.
echo To remove it later:
echo   netsh advfirewall firewall delete rule name="Qoder proxy (TCP %PORT%)"
echo.
if not "%QD_NO_PAUSE%"=="1" pause
