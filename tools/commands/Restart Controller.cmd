@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0..\.."
"%~dp0..\..\venv\Scripts\python.exe" -B -m grand_theft_walk.core.session restart %*
if errorlevel 1 pause
