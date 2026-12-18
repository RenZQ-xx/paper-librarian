@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Please install 64-bit Python 3.11 with the Python Launcher for Windows.
  pause
  exit /b 1
)
py -3.11 -X utf8 scripts\setup.py codex --interactive
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" echo Paper Librarian is ready. Open a new Codex conversation and type $paper-librarian.
if not "%RC%"=="0" echo Setup incomplete. Check the messages above and retry.
pause
exit /b %RC%
