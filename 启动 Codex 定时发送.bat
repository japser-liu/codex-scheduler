@echo off
setlocal
cd /d "%~dp0"

if not exist "codex_scheduler.py" (
  echo [ERROR] codex_scheduler.py was not found next to this launcher.
  pause
  exit /b 1
)

set "LAUNCH="

where pyw.exe >nul 2>nul
if not errorlevel 1 set "LAUNCH=pyw.exe"

if not defined LAUNCH (
  where pythonw.exe >nul 2>nul
  if not errorlevel 1 set "LAUNCH=pythonw.exe"
)

if not defined LAUNCH if exist "D:\python\pythonw.exe" set "LAUNCH=D:\python\pythonw.exe"

if not defined LAUNCH (
  echo [ERROR] No pythonw.exe found. Please install Python 3.10+ first.
  pause
  exit /b 1
)

start "" "%LAUNCH%" "%~dp0codex_scheduler.py"
exit /b 0
