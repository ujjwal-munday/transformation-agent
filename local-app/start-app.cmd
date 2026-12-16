@echo off
title Transformation Agent
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo Creating the Python environment. This happens once.
  py -3.13 -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo Python 3.13 was not found. Install it from https://www.python.org and try again.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "local-app\start_app.py" %*
echo.
pause
