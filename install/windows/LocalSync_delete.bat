@echo off
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
set "TASK_HELPER=%SCRIPT_DIR%LocalSync_task.ps1"
set "POWERSHELL_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"

echo ============================================================
echo  LocalSync - delete Windows startup registration
echo ============================================================
echo.

if not exist "%TASK_HELPER%" (
    echo [ERROR] The Windows scheduled-task helper was not found:
    echo         %TASK_HELPER%
    goto :failed
)

"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%TASK_HELPER%" -Action Delete
if errorlevel 1 (
    echo [ERROR] Elevated LocalSync startup could not be deleted.
    goto :failed
)

echo.
echo LocalSync elevated startup registration is DELETED.
echo The project, database, groups, settings, and history were not deleted.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
echo.
echo The delete operation did not complete successfully.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
