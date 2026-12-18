@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" -X utf8 download_paper.py --permissions
if errorlevel 1 pause
