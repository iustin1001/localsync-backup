@echo off
rem Disable elevated startup without stopping the current LocalSync process.
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
set "TASK_HELPER=%SCRIPT_DIR%LocalSync_task.ps1"
set "POWERSHELL_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"

if not exist "%TASK_HELPER%" (
    echo [ERROR] The Windows scheduled-task helper was not found:
    echo         %TASK_HELPER%
    goto :failed
)

"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%TASK_HELPER%" -Action Disable
if errorlevel 1 (
    echo [ERROR] Elevated Windows startup could not be disabled for %SERVICE_NAME%.
    goto :failed
)

echo %SERVICE_NAME% elevated startup is DISABLED.
echo It will not start automatically at the next Windows sign-in.
echo The current LocalSync process was not changed.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
