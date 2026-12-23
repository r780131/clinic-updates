@echo off
set PYTHONUTF8=1
cd /d "%~dp0"
title Anxin Clinic Weight Management System v7.17
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" main.py
) else (
    python main.py
)
if errorlevel 1 (
    echo.
    echo [ERROR] System exited unexpectedly. Check error_log.txt or run setup_env.bat first.
    pause
)
