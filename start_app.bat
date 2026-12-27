@echo off
setlocal
title Quant Physics Alpha Lab (Port 8086)
cd /d "%~dp0"

set "PIP_CACHE_DIR=%~dp0.pip_cache"
set "npm_config_cache=D:\Software installation\nodejs\npm_cache"
set "npm_config_prefix=D:\Software installation\nodejs\npm_global"

echo ============================================================
echo   QUANT PHYSICS ALPHA LAB  ^|  Pure-Math Microstructure PWA
echo   Endpoint: http://127.0.0.1:8086  (Isolated from :8085)
echo   WhatsApp QR Bridge: http://127.0.0.1:8096 (Auto)
echo   Node.js: D:\Software installation\nodejs\ (Zero C: usage)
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

set "NODE_BIN="
if exist "D:\Software installation\nodejs\node.exe" (
    set "PATH=D:\Software installation\nodejs;D:\Software installation\nodejs\npm_global;%PATH%"
    set "NODE_BIN=D:\Software installation\nodejs\node.exe"
    echo [OK] Using Node.js from D:\Software installation\nodejs\
) else (
    where node >nul 2>nul
    if not errorlevel 1 (
        set "NODE_BIN=node"
    )
)

if defined NODE_BIN (
    if exist "wa_bridge\package.json" (
        if not exist "wa_bridge\node_modules" (
            echo [SETUP] Installing WhatsApp QR Bridge packages on D: ^(first run only^)...
            pushd wa_bridge
            call npm install --no-audit --no-fund
            popd
        )
        echo [LAUNCH] Starting local WhatsApp QR Bridge on http://127.0.0.1:8096 ...
        start "QPAL WhatsApp QR Bridge (8096)" /min /D "%~dp0wa_bridge" "%NODE_BIN%" index.js
    )
) else (
    echo [INFO] Node.js not found in D:\Software installation\nodejs\
)

echo [LAUNCH] Starting FastAPI server strictly on http://127.0.0.1:8086 ...
start "" "http://127.0.0.1:8086"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8086

pause
endlocal
