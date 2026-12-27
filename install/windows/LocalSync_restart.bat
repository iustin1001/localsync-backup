@echo off
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
set "ENABLE_SCRIPT=%SCRIPT_DIR%LocalSync_enable.bat"
set "TASK_HELPER=%SCRIPT_DIR%LocalSync_task.ps1"
set "POWERSHELL_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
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
if not exist "%TASK_HELPER%" (
    echo [ERROR] The Windows scheduled-task helper was not found:
    echo         %TASK_HELPER%
    goto :failed
)
"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%TASK_HELPER%" -Action Restart
if errorlevel 1 (
    echo [ERROR] LocalSync could not be restarted.
    echo Try running this command to see the complete server error:
    echo "%ENABLE_SCRIPT%"
    goto :failed
)

echo.
echo LocalSync restarted with administrator privileges and passed its health check.
echo Open http://127.0.0.1:8082
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
echo.
echo Restart did not complete successfully.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
