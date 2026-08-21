@echo off
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "PROJECT_DIR=%%~fI\"
set "RUN_SCRIPT=%PROJECT_DIR%run.py"
set "STARTUP_LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\%SERVICE_NAME%.lnk"

echo ============================================================
echo  LocalSync - delete Windows startup registration
echo ============================================================
echo.

if not defined APPDATA (
    echo [ERROR] Windows did not provide an APPDATA directory for this account.
    goto :failed
)
where powershell.exe >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Windows PowerShell is required to identify the LocalSync process safely.
    goto :failed
)

if exist "%STARTUP_LINK%" (
    del /f /q "%STARTUP_LINK%"
    if errorlevel 1 (
        echo [ERROR] The startup registration could not be deleted:
        echo         %STARTUP_LINK%
        goto :failed
    )
    echo Startup registration deleted.
) else (
    echo Startup registration was not present.
)

set "LOCALSYNC_RUN_SCRIPT=%RUN_SCRIPT%"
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
    "Write-Host ('Stopped LocalSync processes: ' + $stopped)"
if errorlevel 1 (
    echo [ERROR] The registration was removed, but the running LocalSync process could not be stopped.
    goto :failed
)

echo.
echo LocalSync startup registration is DELETED.
echo The project, database, groups, settings, and history were not deleted.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
echo.
echo The delete operation did not complete successfully.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
