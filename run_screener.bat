@echo off
title NSE Cash Screener v3 - Bullish Harmonics + Volume Spike + 200 DMA
cd /d "%~dp0"

echo ============================================================
echo   NSE Cash Screener v3 (Bullish Harmonics + 200 DMA)
echo ============================================================
echo.

if not exist "harmonics.py" (
    echo [ERROR] harmonics.py nahi mili! Please ZIP ki saari files isi folder me paste karein.
    pause
    exit /b 1
)

echo [0/3] Closing any old server running on port 8765...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8765 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>nul
)

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python nahi mila! Please Python 3.10+ install karein: https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv" (
    echo [1/3] Creating virtual environment...
    python -m venv .venv
)

echo [2/3] Installing / verifying dependencies (including matplotlib)...
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Dependencies install nahi ho payi! Internet connection check karein aur upar ka error screenshot bhejein.
    pause
    exit /b 1
)

echo.
echo [3/3] Starting NSE Cash Screener v3 on http://127.0.0.1:8765/?v=3 ...
echo Browser 2 seconds me automatically open hoga. Band karne ke liye is window ko close karein.
echo.

start "" /min cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765/?v=3"
".venv\Scripts\python.exe" server.py
pause
