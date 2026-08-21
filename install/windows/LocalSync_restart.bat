@echo off
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "PROJECT_DIR=%%~fI\"
set "VENV_PYTHONW=%PROJECT_DIR%.venv\Scripts\pythonw.exe"
set "RUN_SCRIPT=%PROJECT_DIR%run.py"
set "ENABLE_SCRIPT=%SCRIPT_DIR%LocalSync_enable.bat"
set "SKIP_PREFLIGHT="
if /i "%~1"=="--skip-preflight" set "SKIP_PREFLIGHT=1"

echo ============================================================
echo  LocalSync - restart
echo ============================================================
echo.

if defined SKIP_PREFLIGHT goto :restart_process

if not exist "%ENABLE_SCRIPT%" (
    echo [ERROR] The dependency preflight script was not found:
    echo         %ENABLE_SCRIPT%
    goto :failed
)

set "RESTART_NO_PAUSE=%LOCALSYNC_NO_PAUSE%"
set "LOCALSYNC_NO_PAUSE=1"
call "%ENABLE_SCRIPT%" --check-only
set "PREFLIGHT_RESULT=%ERRORLEVEL%"
set "LOCALSYNC_NO_PAUSE=%RESTART_NO_PAUSE%"
if not "%PREFLIGHT_RESULT%"=="0" (
    echo [ERROR] LocalSync was not restarted because its preflight failed.
    goto :failed
)

:restart_process
set "LOCALSYNC_RUN_SCRIPT=%RUN_SCRIPT%"
set "LOCALSYNC_PYTHONW_EXE=%VENV_PYTHONW%"
set "LOCALSYNC_PROJECT_DIR=%PROJECT_DIR%"

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ErrorActionPreference = 'Stop';" ^
    "if ($env:LOCALSYNC_SKIP_PROCESS_ACTIONS -eq '1') { Write-Host 'Process action skipped for script test.'; exit 0 };" ^
    "$runPath = [IO.Path]::GetFullPath($env:LOCALSYNC_RUN_SCRIPT).Replace('/', '\');" ^
    "$stopped = 0;" ^
    "foreach ($process in (Get-CimInstance Win32_Process -Filter 'Name=''python.exe'' OR Name=''pythonw.exe''')) {" ^
    "  $command = [string]$process.CommandLine;" ^
    "  if ($command.Replace('/', '\').IndexOf($runPath, [StringComparison]::OrdinalIgnoreCase) -ge 0) {" ^
    "    Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop;" ^
    "    $stopped++;" ^
    "  }" ^
    "}" ^
    "if ($stopped -gt 0) { Start-Sleep -Milliseconds 500 };" ^
    "$argument = [char]34 + $env:LOCALSYNC_RUN_SCRIPT + [char]34;" ^
    "$newProcess = Start-Process -FilePath $env:LOCALSYNC_PYTHONW_EXE -ArgumentList $argument -WorkingDirectory $env:LOCALSYNC_PROJECT_DIR -WindowStyle Hidden -PassThru;" ^
    "$healthy = $false;" ^
    "for ($attempt = 0; $attempt -lt 20; $attempt++) {" ^
    "  Start-Sleep -Milliseconds 250;" ^
    "  if ($newProcess.HasExited) { break };" ^
    "  try {" ^
    "    $response = Invoke-RestMethod -Uri 'http://127.0.0.1:8082/api/health' -TimeoutSec 1;" ^
    "    if ($response.status -eq 'ok') { $healthy = $true; break };" ^
    "  } catch {}" ^
    "}" ^
    "if (-not $healthy) {" ^
    "  if (-not $newProcess.HasExited) { Stop-Process -Id $newProcess.Id -Force -ErrorAction SilentlyContinue };" ^
    "  throw 'LocalSync did not become healthy at http://127.0.0.1:8082/api/health';" ^
    "}" ^
    "Write-Host ('Stopped LocalSync processes: ' + $stopped);" ^
    "Write-Host ('Started LocalSync process: ' + $newProcess.Id)"
if errorlevel 1 (
    echo [ERROR] LocalSync could not be restarted.
    echo Try running this command to see the complete server error:
    echo "%PROJECT_DIR%.venv\Scripts\python.exe" "%RUN_SCRIPT%"
    goto :failed
)

echo.
echo LocalSync restarted successfully and passed its health check.
echo Open http://127.0.0.1:8082
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
echo.
echo Restart did not complete successfully.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
