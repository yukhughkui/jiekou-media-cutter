@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title JieKou - Local Audio and Video Cutter

set "PYEXE="
for %%V in (3.13 3.12 3.11 3.10) do (
  if not defined PYEXE (
    py -%%V -c "import sys" >nul 2>nul && set "PYEXE=py -%%V"
  )
)
if not defined PYEXE (
  python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE (
  py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul && set "PYEXE=py -3"
)
if not defined PYEXE (
  echo.
  echo   Python 3.9 or newer was not found.
  echo   Please install Python from https://www.python.org/downloads/
  echo   and check "Add python.exe to PATH" during setup.
  echo.
  pause
  exit /b 1
)

%PYEXE% server.py %*
if errorlevel 1 (
  echo.
  echo   The program exited unexpectedly. See the messages above.
  echo.
  pause
)
endlocal