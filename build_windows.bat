@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher ^(py^) was not found. Install 64-bit Python 3.11 or 3.12 first.
  pause
  exit /b 1
)
py -m pip install -r requirements-build.txt
if errorlevel 1 goto :fail
py -m PyInstaller --noconfirm --clean --onefile --windowed --name "SpaceRings" --icon "space_rings.ico" --add-data "space_rings.ico;." app.py
if errorlevel 1 goto :fail
echo.
echo Build complete: %CD%\dist\SpaceRings.exe
pause
exit /b 0
:fail
echo.
echo Build failed. Review the messages above.
pause
exit /b 1
