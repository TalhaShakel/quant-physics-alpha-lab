@echo off
setlocal
title Quant Physics Alpha Lab (Port 8086)
cd /d "%~dp0"

echo ============================================================
echo   QUANT PHYSICS ALPHA LAB  ^|  Pure-Math Microstructure PWA
echo   Endpoint: http://127.0.0.1:8086  (Isolated from :8085)
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    pause
    exit /b 1
)

if not exist ".venv" (
    echo [SETUP] Creating isolated virtual environment in .venv ...
    python -m venv .venv
)

call ".venv\Scripts\activate.bat"

echo [SETUP] Verifying Python dependencies...
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt

echo [LAUNCH] Starting FastAPI server strictly on http://127.0.0.1:8086 ...
start "" "http://127.0.0.1:8086"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8086

pause
endlocal
