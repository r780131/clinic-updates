@echo off
set PYTHONUTF8=1
cd /d "%~dp0"
echo ============================================================
echo   Anxin Clinic Weight Management System v7.23 - Env Setup
echo ============================================================
python --version >nul 2>&1
if errorlevel 1 goto :nopython
if exist "venv\Scripts\python.exe" goto :havevenv
echo [1/3] Creating virtual environment venv ...
python -m venv venv
if errorlevel 1 goto :globalinstall
goto :install
:havevenv
echo [1/3] Existing venv folder detected, skipping creation.
goto :install
:globalinstall
echo [WARN] Failed to create venv. Installing packages globally ...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto :installfail
goto :done
:install
echo [2/3] Upgrading pip ...
"venv\Scripts\python.exe" -m pip install --upgrade pip
echo [3/3] Installing required packages ...
"venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :installfail
goto :done
:nopython
echo [ERROR] Python not found. Please install Python 3.10 or newer and check Add Python to PATH.
pause
exit /b 1
:installfail
echo [ERROR] Package installation failed. Check your network or antivirus settings.
pause
exit /b 1
:done
echo.
echo ============================================================
echo   Setup complete. Run start_system.bat to launch the app.
echo ============================================================
pause
