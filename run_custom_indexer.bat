@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
title Custom Python Indexer Control Center
cd /d %~dp0
setlocal

echo =======================================================
echo           Custom Python Indexer Runner
echo =======================================================
echo.
echo [Usage]
echo Edit the command line below to customize your indexing task.
echo.
echo  -b : Target board name (e.g., jp, trs, noc)
echo  -c : Target category name (wrap in quotes if it contains spaces)
echo  -f : Force re-index (ignore timestamps; remove -f if not needed)
echo  -s : Start date (e.g., 2026-06-01 or "2026-06-01 12:00:00")
echo  -e : End date (e.g., 2026-06-15 or "2026-06-15 23:59:59")
echo.
echo =======================================================
echo [Examples]
echo  1) Force re-index a specific board:
echo     python indexer_max.py -b trs -f
echo.
echo  2) Force re-index a category within a date range:
echo     python indexer_max.py -b jp -c "category_name" -f -s "2026-06-01" -e "2026-06-15"
echo.
echo  3) Force re-index posts from a start date to now:
echo     python indexer_max.py -b jp -f -s "2026-06-01"
echo =======================================================
echo.

:: 1. Auto-start Llama.cpp BGE-M3 servers if ports 8082/8083 are not listening
set PORT1=8082
set PORT2=8083
set STARTED_PORT1=0
set STARTED_PORT2=0

netstat -ano | findstr ":%PORT1% " | findstr "LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [START] Starting GPU 0 Llama.cpp server ^(Port %PORT1%^)...
    start /min "Llama.cpp - BGE-M3 GPU 0 (%PORT1%)" cmd /c "title Llama.cpp - BGE-M3 GPU 0 & set CUDA_VISIBLE_DEVICES=0 & C:\llama-cpp\llama-server.exe -m C:\llama-cpp\models\bge-m3.gguf --host 127.0.0.1 --port %PORT1% -ngl 99 --embedding -fa on -c 16384 -b 8192 -ub 8192 -np 2 -cb"
    set STARTED_PORT1=1
) else (
    echo [INFO] GPU 0 Llama.cpp server is already running ^(Port %PORT1%^).
)

netstat -ano | findstr ":%PORT2% " | findstr "LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [START] Starting GPU 1 Llama.cpp server ^(Port %PORT2%^)...
    start /min "Llama.cpp - BGE-M3 GPU 1 (%PORT2%)" cmd /c "title Llama.cpp - BGE-M3 GPU 1 & set CUDA_VISIBLE_DEVICES=1 & C:\llama-cpp\llama-server.exe -m C:\llama-cpp\models\bge-m3.gguf --host 127.0.0.1 --port %PORT2% -ngl 99 --embedding -fa on -c 16384 -b 8192 -ub 8192 -np 2 -cb"
    set STARTED_PORT2=1
) else (
    echo [INFO] GPU 1 Llama.cpp server is already running ^(Port %PORT2%^).
)
echo.

:: 2. Activate virtual environment
IF EXIST "venv" (
    call venv\Scripts\activate
)

:: 3. Run custom indexer command (edit this line as needed)
python indexer_max.py -b trs -f

:: 4. Stop only the Llama.cpp servers launched by this script
echo.
if "%STARTED_PORT1%"=="1" (
    echo [EXIT] Stopping GPU 0 Llama.cpp server ^(Port %PORT1%^)...
    powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT1% -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }"
    taskkill /FI "WINDOWTITLE eq Llama.cpp - BGE-M3 GPU 0*" /T /F >nul 2>&1
)
if "%STARTED_PORT2%"=="1" (
    echo [EXIT] Stopping GPU 1 Llama.cpp server ^(Port %PORT2%^)...
    powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT2% -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }"
    taskkill /FI "WINDOWTITLE eq Llama.cpp - BGE-M3 GPU 1*" /T /F >nul 2>&1
)

echo.
echo [DONE] All tasks finished.
pause
