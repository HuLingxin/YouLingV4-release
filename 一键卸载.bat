@echo off
setlocal EnableExtensions EnableDelayedExpansion

rem YouLing V4 uninstall helper (Windows).
rem Usage: uninstall.bat [/yes] [/all]
rem   /yes : no prompts, remove regenerable content, keep market_data
rem   /all : no prompts, also remove market_data
rem Only files inside this folder are touched; nothing is installed system-wide,
rem so deleting this folder afterwards is safe too.

rem Capture the script folder BEFORE parsing args: in cmd, "shift" also shifts
rem %0, which would make a later %~dp0 expand to the current drive root.
set "APP_DIR=%~dp0"

rem Safety: only ever act inside a real YouLing program folder.
if not exist "%APP_DIR%config.py" (
    echo Refusing to run: "%APP_DIR%" does not look like the YouLing program folder.
    echo config.py was not found there, so nothing will be deleted.
    pause
    exit /b 1
)
cd /d "%APP_DIR%"

set "ASSUME_YES="
set "ALSO_DATA="
:parse_args
if /i "%~1"=="/yes" ( set "ASSUME_YES=1" & shift & goto :parse_args )
if /i "%~1"=="/all" ( set "ASSUME_YES=1" & set "ALSO_DATA=1" & shift & goto :parse_args )

set "VENV_DIR=%APP_DIR%venv"
set "SETTINGS=%APP_DIR%data\settings.ini"

echo ============================================================
echo  YouLing uninstall helper
echo  Folder: %APP_DIR%
echo ============================================================
echo.

rem --- best effort: refuse to run while the app is still up ---
set "RUNNING="
for /f "usebackq tokens=*" %%L in (`wmic process where "name like 'pythonw%%'" get CommandLine 2^>nul`) do (
    echo %%L | findstr /i /c:"%APP_DIR%" >nul && set "RUNNING=1"
)
if defined RUNNING (
    echo The app still looks like it is running from this folder.
    echo Right-click the tray icon, choose the exit item, then run this file again.
    pause
    exit /b 1
)

rem --- show where quote data lives before the settings file is deleted ---
set "EXT_HINT="
if exist "%SETTINGS%" (
    for /f "usebackq tokens=1,* delims==" %%K in (`findstr /i /c:"work_dir" /c:"tdx_path" "%SETTINGS%" 2^>nul`) do (
        echo [settings] %%K = %%L
        set "EXT_HINT=1"
    )
)
if defined EXT_HINT (
    echo If that directory is OUTSIDE this folder, delete it manually afterwards.
    echo.
)

if defined ASSUME_YES goto :do_clean

choice /c YN /n /t 20 /d N /m "Remove venv, logs, data_analysis, caches and data\settings.ini? [Y=yes N=no, default N] "
if errorlevel 2 goto :kept

:do_clean
if exist "%VENV_DIR%" rmdir /s /q "%VENV_DIR%"
if exist "%APP_DIR%logs" rmdir /s /q "%APP_DIR%logs"
if exist "%APP_DIR%data_analysis" rmdir /s /q "%APP_DIR%data_analysis"
if exist "%APP_DIR%.pytest_cache" rmdir /s /q "%APP_DIR%.pytest_cache"
for %%D in ("%APP_DIR%" "%APP_DIR%engine" "%APP_DIR%ui" "%APP_DIR%data" "%APP_DIR%domain" "%APP_DIR%scripts" "%APP_DIR%tests") do @if exist "%%~D\__pycache__" rmdir /s /q "%%~D\__pycache__"
if exist "%APP_DIR%market_data\app.lock" del /q /f "%APP_DIR%market_data\app.lock"
if exist "%SETTINGS%" del /q /f "%SETTINGS%"
if exist "%SETTINGS%.tmp" del /q /f "%SETTINGS%.tmp"
echo Regenerable content removed.
echo.

if defined ALSO_DATA goto :do_data
choice /c YN /n /t 20 /d N /m "Also delete market_data (quote data, several GB)? [Y=yes N=no, default N] "
if errorlevel 2 goto :after_data

:do_data
if exist "%APP_DIR%market_data" rmdir /s /q "%APP_DIR%market_data"
echo market_data removed.
echo.

:after_data
rem --- remove the "run at logon" entry written by 设置 -> 启动 -> 开机自启动 ---
rem Best effort (both keep/remove paths): the value points at this folder's venv
rem pythonw, so leaving it behind makes Windows try to start a deleted program
rem on every logon. Only this one value is touched.
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "YouLingV4" /f >nul 2>nul
echo Done. Only source code and your own files are left in this folder.
echo To remove everything, just delete this folder.
echo If you used YouLing V4.1.5 or older, an old settings copy may remain in the registry:
echo     reg delete "HKCU\Software\YouLing\V4" /f
echo (data\settings.ini holds your plaintext push token; it is removed above.)
if not defined ASSUME_YES pause
exit /b 0

:kept
echo Nothing was deleted.
pause
exit /b 0
