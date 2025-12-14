@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ====== Config ======
set "APP_SCRIPT=p99_chess_gui.py"
set "VENV_DIR=.venv"
set "REQ_FILE=requirements.txt"
set "MIN_PY_MAJOR=3"
set "MIN_PY_MINOR=8"
set "RECOMMENDED_PY=3.10.6"

REM Use UTF-8
chcp 65001 >nul

REM Jump to the folder where this .bat lives
cd /d "%~dp0"

title P99 Chess - Installer/Launcher

REM ====== Basic checks ======
if not exist "%APP_SCRIPT%" (
  echo ERROR: "%APP_SCRIPT%" not found in:
  echo   %CD%
  echo.
  echo Put launcher.bat in the same folder as %APP_SCRIPT%.
  pause
  exit /b 1
)

REM ====== Choose Python command ======
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul && set "PY_CMD=python"
)

if not defined PY_CMD (
  echo ERROR: Python not found.
  echo Install Python 3 from python.org and check "Add Python to PATH".
  echo Recommended version: %RECOMMENDED_PY%
  pause
  exit /b 1
)

REM ====== Check Python version ======
REM We ask Python to print "MAJOR MINOR MICRO" and parse it here.
for /f "usebackq tokens=1,2,3" %%A in (`%PY_CMD% -c "import sys; print(sys.version_info.major, sys.version_info.minor, sys.version_info.micro)"`) do (
  set "PY_MAJOR=%%A"
  set "PY_MINOR=%%B"
  set "PY_MICRO=%%C"
)

if not defined PY_MAJOR (
  echo ERROR: Failed to read Python version.
  echo Recommended version: %RECOMMENDED_PY%
  pause
  exit /b 1
)

echo Detected Python: !PY_MAJOR!.!PY_MINOR!.!PY_MICRO!

REM Reject < 3.8
if !PY_MAJOR! LSS %MIN_PY_MAJOR% goto :PY_TOO_OLD
if !PY_MAJOR! EQU %MIN_PY_MAJOR% (
  if !PY_MINOR! LSS %MIN_PY_MINOR% goto :PY_TOO_OLD
)

REM Recommend 3.10.x specifically
if not "!PY_MAJOR!.!PY_MINOR!"=="3.10" (
  echo.
  echo NOTE: This will run on Python 3.8+,
  echo       but %RECOMMENDED_PY% is recommended as a common "middle-ground" version.
  echo.
)

goto :PY_OK

:PY_TOO_OLD
echo.
echo ERROR: Python !PY_MAJOR!.!PY_MINOR!.!PY_MICRO! is too old.
echo This app requires Python %MIN_PY_MAJOR%.%MIN_PY_MINOR% or newer.
echo Recommended version: %RECOMMENDED_PY%
pause
exit /b 1

:PY_OK

REM ====== Ensure requirements.txt exists (optional convenience) ======
if not exist "%REQ_FILE%" (
  >"%REQ_FILE%" (
    echo python-chess^>=1.999
    echo pyperclip^>=1.8
  )
) else (
  REM Auto-fix common mistake: "chess" -> "python-chess"
  findstr /i /r "^ *chess\>" "%REQ_FILE%" >nul 2>nul
  if not errorlevel 1 (
    echo Detected "chess" in requirements.txt - fixing to "python-chess"...
    powershell -NoProfile -Command ^
      "(Get-Content '%REQ_FILE%') -replace '^\s*chess\b','python-chess' | Set-Content '%REQ_FILE%'"
  )
)

REM ====== Create venv if missing ======
if not exist "%VENV_DIR%\Scripts\python.exe" (
  echo Creating virtual environment in "%VENV_DIR%"...
  %PY_CMD% -m venv "%VENV_DIR%"
  if errorlevel 1 (
    echo ERROR: Failed to create venv.
    pause
    exit /b 1
  )
)

set "VENV_PY=%CD%\%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%CD%\%VENV_DIR%\Scripts\pythonw.exe"
set "VENV_PIP=%CD%\%VENV_DIR%\Scripts\pip.exe"

REM ====== Upgrade pip (safe) ======
echo Ensuring pip is up to date...
"%VENV_PY%" -m pip install --upgrade pip >nul 2>nul

REM ====== Install deps ======
echo Installing dependencies (first run may take a moment)...
"%VENV_PIP%" install -r "%REQ_FILE%"
if errorlevel 1 (
  echo.
  echo ERROR: Dependency install failed.
  echo Try manual install:
  echo   "%VENV_PY%" -m pip install chess pyperclip
  echo.
  pause
  exit /b 1
)

REM ====== Launch ======
echo Launching %APP_SCRIPT% ...
if exist "%VENV_PYW%" (
  start "" "%VENV_PYW%" "%CD%\%APP_SCRIPT%"
) else (
  start "" "%VENV_PY%" "%CD%\%APP_SCRIPT%"
)

exit /b 0
