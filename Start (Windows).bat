@echo off
rem Double-click this file to start FF TCG Price Tracker on Windows.
title FF TCG Price Tracker
cd /d "%~dp0"
where py >nul 2>nul && (py -3 app.py & goto :end)
where python >nul 2>nul && (python -c "import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)" >nul 2>nul && (python app.py & goto :end))
echo Python 3 is needed to run this app.
echo Opening the Python download page. Install it (tick "Add python.exe to PATH"), then double-click this file again.
start "" "https://www.python.org/downloads/windows/"
:end
pause
