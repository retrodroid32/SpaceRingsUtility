@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher ^(py^) was not found. Install 64-bit Python 3.11 or 3.12 first.
  pause
  exit /b 1
)
py -c "import PySide6, psutil, send2trash" >nul 2>nul
if errorlevel 1 (
  echo Installing Space Rings runtime dependencies...
  py -m pip install -r requirements.txt
  if errorlevel 1 goto :fail
)
py app.py
exit /b %errorlevel%
:fail
echo.
echo Dependency installation failed. Review the messages above.
pause
exit /b 1
