@echo off
setlocal EnableExtensions

set "SERVICE_NAME=LocalSync"
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "PROJECT_DIR=%%~fI\"
set "VENV_DIR=%PROJECT_DIR%.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYTHONW=%VENV_DIR%\Scripts\pythonw.exe"
set "RUN_SCRIPT=%PROJECT_DIR%run.py"
set "REQUIREMENTS_FILE=%PROJECT_DIR%requirements.txt"
set "TASK_HELPER=%SCRIPT_DIR%LocalSync_task.ps1"
set "POWERSHELL_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
set "CHECK_ONLY="
if /i "%~1"=="--check-only" set "CHECK_ONLY=1"

echo ============================================================
echo  LocalSync - dependency check and Windows startup setup
echo ============================================================
echo.

echo [1/6] Checking project files...
if not exist "%RUN_SCRIPT%" (
    echo [ERROR] LocalSync was not found at:
    echo         %RUN_SCRIPT%
    goto :failed
)
if not exist "%REQUIREMENTS_FILE%" (
    echo [ERROR] The dependency list was not found at:
    echo         %REQUIREMENTS_FILE%
    goto :failed
)
if not exist "%TASK_HELPER%" (
    echo [ERROR] The Windows scheduled-task helper was not found at:
    echo         %TASK_HELPER%
    goto :failed
)
if not defined APPDATA (
    echo [ERROR] Windows did not provide an APPDATA directory for this account.
    goto :failed
)
if not exist "%POWERSHELL_EXE%" (
    echo [ERROR] Windows PowerShell is required to register elevated startup.
    echo         Install or repair Windows PowerShell, then run this script again.
    goto :failed
)

pushd "%PROJECT_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] The project directory could not be opened:
    echo         %PROJECT_DIR%
    goto :failed
)
set "PROJECT_OPEN=1"

echo [2/6] Checking the Python virtual environment...
if exist "%VENV_PYTHON%" goto :check_python_version

echo       No usable .venv was found. Creating it now...
set "PYTHON_LAUNCHER="
where py.exe >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "PYTHON_LAUNCHER=py -3"
)
if defined PYTHON_LAUNCHER goto :create_venv

where python.exe >nul 2>&1
if not errorlevel 1 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "PYTHON_LAUNCHER=python"
)
if not defined PYTHON_LAUNCHER (
    echo [ERROR] Python 3.10 or newer is not installed or is not available in PATH.
    echo.
    echo Install the 64-bit Windows version of Python from:
    echo https://www.python.org/downloads/windows/
    echo During setup, enable "Add python.exe to PATH" and keep pip, venv,
    echo Tcl/Tk, and the Python launcher selected. Then run this script again.
    goto :failed
)

:create_venv
%PYTHON_LAUNCHER% -m venv "%VENV_DIR%"
if errorlevel 1 (
    echo [ERROR] Python could not create the virtual environment.
    echo.
    echo Repair or reinstall Python with the pip and venv components, then run:
    echo %PYTHON_LAUNCHER% -m venv "%VENV_DIR%"
    goto :failed
)

:check_python_version
"%VENV_PYTHON%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] The existing .venv does not contain Python 3.10 or newer.
    echo.
    echo Install Python 3.10 or newer, rename or remove this environment:
    echo %VENV_DIR%
    echo Then run this enable script again so it can create a compatible .venv.
    goto :failed
)
if not exist "%VENV_PYTHONW%" (
    echo [ERROR] pythonw.exe is missing from the virtual environment:
    echo         %VENV_PYTHONW%
    echo Reinstall the full Windows version of Python and recreate .venv.
    goto :failed
)
"%VENV_PYTHON%" --version

echo [3/6] Checking pip...
"%VENV_PYTHON%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo       pip is missing. Attempting to install it...
    "%VENV_PYTHON%" -m ensurepip --upgrade
    if errorlevel 1 (
        echo [ERROR] pip could not be installed in .venv.
        echo Repair Python with the pip component enabled, then recreate .venv.
        goto :failed
    )
)

echo [4/6] Installing or verifying requirements.txt...
"%VENV_PYTHON%" -m pip install --disable-pip-version-check --no-input --quiet -r "%REQUIREMENTS_FILE%"
if errorlevel 1 (
    echo [ERROR] Automatic dependency installation failed.
    echo.
    echo Check the Internet connection or proxy, then run this command manually:
    echo "%VENV_PYTHON%" -m pip install -r "%REQUIREMENTS_FILE%"
    echo.
    echo Required Python packages are listed in:
    echo %REQUIREMENTS_FILE%
    goto :failed
)
echo       All packages from requirements.txt are ready.

echo [5/6] Validating LocalSync...
"%VENV_PYTHON%" -c "import fastapi, uvicorn; from app.main import app; from app.storage_dashboard import describe_smart_provider; print('      FastAPI, Uvicorn, and LocalSync are ready.'); print('      SMART: ' + describe_smart_provider())"
if errorlevel 1 (
    echo [ERROR] A required component could not be imported.
    echo.
    echo Run this command and review its error:
    echo "%VENV_PYTHON%" -c "import fastapi, uvicorn; from app.main import app"
    goto :failed
)

if defined CHECK_ONLY (
    if defined PROJECT_OPEN popd
    echo.
    echo LocalSync dependency preflight completed successfully.
    echo Windows startup was not changed.
    if not defined LOCALSYNC_NO_PAUSE pause
    exit /b 0
)

echo [6/6] Registering elevated Windows startup...
echo       Windows may request administrator approval once.
"%POWERSHELL_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%TASK_HELPER%" -Action Enable
if errorlevel 1 (
    echo [ERROR] Elevated Windows startup could not be enabled for %SERVICE_NAME%.
    goto :failed
)

if defined PROJECT_OPEN popd
echo.
echo %SERVICE_NAME% elevated startup is ENABLED.
echo All required components were checked successfully.
echo LocalSync is running as administrator now and will do so whenever this account signs in.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 0

:failed
if defined PROJECT_OPEN popd
echo.
echo Startup was NOT enabled. Correct the message above and run this script again.
if not defined LOCALSYNC_NO_PAUSE pause
exit /b 1
