@echo off
setlocal EnableExtensions
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

set "APP_DIR=%~dp0"
set "VENV_DIR=%APP_DIR%venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYTHONW=%VENV_DIR%\Scripts\pythonw.exe"

rem Explicitly point Qt to the bundled PyQt5 plugins so Store Python does not resolve qwindows.dll under WindowsApps.
if exist "%VENV_DIR%\Lib\site-packages\PyQt5\Qt5\plugins\platforms" (
    set "QT_PLUGIN_PATH=%VENV_DIR%\Lib\site-packages\PyQt5\Qt5\plugins"
    set "QT_QPA_PLATFORM_PLUGIN_PATH=%VENV_DIR%\Lib\site-packages\PyQt5\Qt5\plugins"
    set "PATH=%VENV_DIR%\Lib\site-packages\PyQt5\Qt5\bin;%PATH%"
)

if not exist "%APP_DIR%market_data" mkdir "%APP_DIR%market_data"
if not exist "%APP_DIR%logs" mkdir "%APP_DIR%logs"
if not exist "%APP_DIR%data_analysis" mkdir "%APP_DIR%data_analysis"

rem Microsoft Store Python resolves Qt plugins under WindowsApps and can fail to load PyQt5.
where python >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)"') do set "PY_EXE=%%P"
    echo !PY_EXE! | findstr /i "WindowsApps" >nul && echo Warning: Microsoft Store Python detected. Prefer the python.org installer - Store Python may fail to load Qt plugins.
)

if exist "%VENV_PYTHON%" (
    call :check_deps
    if errorlevel 1 goto :install_deps
    goto :run_app
)

:create_venv
set "PYTHON_CMD="
where python >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=python"
if not defined PYTHON_CMD (
    where py >nul 2>nul
    if not errorlevel 1 set "PYTHON_CMD=py -3"
)
if not defined PYTHON_CMD (
    echo Python was not found in PATH.
    echo Please install Python 3.10-3.12 from https://www.python.org/downloads/
    echo During installation, check "Add Python to PATH", then run this file again.
    pause
    exit /b 1
)

%PYTHON_CMD% -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info[:2] < (3, 13) else 1)" >nul 2>nul
if errorlevel 1 (
    echo Python 3.10-3.12 is required.
    echo Current Python is outside the supported range or is not a working Python installation.
    pause
    exit /b 1
)

echo Creating virtual environment in "%VENV_DIR%" ...
%PYTHON_CMD% -m venv "%VENV_DIR%"
if not exist "%VENV_PYTHON%" (
    echo Failed to create the virtual environment.
    pause
    exit /b 1
)

:install_deps
echo Installing dependencies into the virtual environment...
call :pip_install --upgrade pip
if errorlevel 1 goto :fail_deps
call :pip_install -r "%APP_DIR%requirements.txt"
if errorlevel 1 goto :fail_deps
goto :run_app

:pip_install
rem Tsinghua mirror first (much faster on mainland networks), then the default index.
set "MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple"
set "PIP_INSTALL_LOG=%APP_DIR%logs\pip_install.log"
echo [pip] %DATE% %TIME% mirror attempt: pip install -i %MIRROR% %* >"%PIP_INSTALL_LOG%" 2>&1
"%VENV_PYTHON%" -m pip install -i "%MIRROR%" --timeout 30 --retries 2 %* >>"%PIP_INSTALL_LOG%" 2>&1
if not errorlevel 1 exit /b 0
echo [pip] mirror failed, retrying with the default index... >>"%PIP_INSTALL_LOG%" 2>&1
"%VENV_PYTHON%" -m pip install --timeout 30 --retries 2 %* >>"%PIP_INSTALL_LOG%" 2>&1
if errorlevel 1 exit /b 1
exit /b 0

:fail_deps
echo Dependency installation failed.
echo Details were written to "%APP_DIR%logs\pip_install.log".
echo If pip reports "No matching distribution", the pinned version does not support your Python version.
pause
exit /b 1

:check_deps
"%VENV_PYTHON%" -c "import PyQt5, pyqtgraph, pandas, numpy, mootdx, pytdx, eltdx, apscheduler, pypinyin" >nul 2>nul
exit /b %errorlevel%

:run_app
echo Starting YouLing V4.0...
if not exist "%VENV_PYTHONW%" (
    echo pythonw.exe was not found in the virtual environment.
    echo Please delete the venv folder and run this file again.
    pause
    exit /b 1
)
start "" "%VENV_PYTHONW%" "%APP_DIR%main.py" ui
endlocal
exit /b 0
