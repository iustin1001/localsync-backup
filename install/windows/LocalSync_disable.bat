@echo off
rem Disable startup without stopping the current LocalSync process.
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "STARTUP_LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\%SERVICE_NAME%.lnk"

if not exist "%STARTUP_LINK%" (
    echo %SERVICE_NAME% startup is already DISABLED.
    echo The current LocalSync process was not changed.
    if not defined LOCALSYNC_NO_PAUSE pause
    exit /b 0
)

del /f /q "%STARTUP_LINK%"
if errorlevel 1 (
    echo [ERROR] Windows startup could not be disabled for %SERVICE_NAME%.
    if not defined LOCALSYNC_NO_PAUSE pause
    exit /b 1
)

echo %SERVICE_NAME% startup is DISABLED.
echo It will not start automatically at the next Windows sign-in.
echo The current LocalSync process was not changed.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0
