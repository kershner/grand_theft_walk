@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
"%~dp0venv\Scripts\python.exe" -B -m grand_theft_walk.streaming.launch --mode prod %*
if errorlevel 1 pause
