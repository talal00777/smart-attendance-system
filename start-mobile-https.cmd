@echo off
setlocal
if /I "%~1"=="--check" goto check
if not "%~1"=="" goto usage
echo Keep this window open while testing on your phone.
echo Wait for the verified Mobile test URL and fresh invitations below.
"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\mobile_https.py" --start
set "mobile_exit=%ERRORLEVEL%"
echo.
echo Mobile HTTPS launcher has stopped. The temporary URL is no longer available.
pause
exit /b %mobile_exit%

:check
"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\mobile_https.py" --check
exit /b %ERRORLEVEL%

:usage
echo Usage: start-mobile-https.cmd [--check]
exit /b 2
