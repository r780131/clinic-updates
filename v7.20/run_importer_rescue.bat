@echo off
set PYTHONUTF8=1
cd /d "%~dp0"
title Anxin Clinic Rescue Importer v7.20
echo [INFO] Rescue importer only. Normal import is built into the management system.
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" import_standalone.py
) else (
    python import_standalone.py
)
if errorlevel 1 (
    echo.
    echo [ERROR] Rescue importer exited with an error. Run setup_env.bat first.
    pause
)
