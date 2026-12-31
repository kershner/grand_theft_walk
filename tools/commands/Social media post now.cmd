@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0..\.."
echo Running social media post...
"%~dp0..\..\venv\Scripts\python.exe" -u -B -m grand_theft_walk.streaming.social %*
set "post_exit_code=%errorlevel%"
echo.
echo Social media post command exited with code %post_exit_code%.
pause
exit /b %post_exit_code%
