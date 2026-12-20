@echo off
chcp 65001 > nul
set PYTHONIOENCODING=utf-8
title 파이썬 인덱서 수동 실행 (Custom Indexer)
cd /d %~dp0
setlocal

echo =======================================================
echo          파이썬 인덱서 수동 실행 배치 파일
echo =======================================================
echo.
echo [사용 방법]
echo 다음 줄의 코드를 직접 수정하여 원하는 작업을 지정하세요.
echo.
echo  -b : 작업할 게시판 이름 (예: jp)
echo  -c : 카테고리 이름 (예: "아내의기쁨") ※ 띄어쓰기가 있다면 따옴표 포함
echo  -f : 강제 재작업 옵션 (시간 상관없이 강제 삭제 및 재입력. 필요 없으면 -f 지울 것)
echo  -s : 시작 일자 (예: 2026-06-01 또는 2026-06-01 12:00:00)
echo  -e : 종료 일자 (예: 2026-06-15 또는 2026-06-15 23:59:59)
echo.
echo =======================================================
echo [사용자 설정 예시 가이드]
echo  1) 특정 게시판을 강제 인덱싱할 때 (기본)
echo     python indexer_max.py -b trs -f
echo.
echo  2) 특정 일자 범위를 지정해서 강제 인덱싱할 때 (from ~ to)
echo     python indexer_max.py -b jp -c "아내의기쁨" -f -s "2026-06-01" -e "2026-06-15"
echo.
echo  3) 특정 일자 이후의 데이터만 강제 인덱싱할 때 (from ~ 현재)
echo     python indexer_max.py -b jp -c "아내의기쁨" -f -s "2026-06-01"
echo =======================================================
echo.

:: 1. Llama.cpp 임베딩 서버 자동 실행 (포트 8082, 8083 미실행 시에만 기동)
set PORT1=8082
set PORT2=8083
set STARTED_PORT1=0
set STARTED_PORT2=0

netstat -ano | findstr ":%PORT1% " | findstr "LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [START] GPU 0 Llama.cpp 서버 시작 중 ^(Port %PORT1%^)...
    start /min "Llama.cpp - BGE-M3 GPU 0 (%PORT1%)" cmd /c "title Llama.cpp - BGE-M3 GPU 0 & set CUDA_VISIBLE_DEVICES=0 & C:\llama-cpp\llama-server.exe -m C:\llama-cpp\models\bge-m3.gguf --host 127.0.0.1 --port %PORT1% -ngl 99 --embedding -fa on -c 16384 -b 8192 -ub 8192 -np 2 -cb"
    set STARTED_PORT1=1
) else (
    echo [INFO] GPU 0 Llama.cpp 서버가 이미 실행 중입니다 ^(Port %PORT1%^).
)

netstat -ano | findstr ":%PORT2% " | findstr "LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [START] GPU 1 Llama.cpp 서버 시작 중 ^(Port %PORT2%^)...
    start /min "Llama.cpp - BGE-M3 GPU 1 (%PORT2%)" cmd /c "title Llama.cpp - BGE-M3 GPU 1 & set CUDA_VISIBLE_DEVICES=1 & C:\llama-cpp\llama-server.exe -m C:\llama-cpp\models\bge-m3.gguf --host 127.0.0.1 --port %PORT2% -ngl 99 --embedding -fa on -c 16384 -b 8192 -ub 8192 -np 2 -cb"
    set STARTED_PORT2=1
) else (
    echo [INFO] GPU 1 Llama.cpp 서버가 이미 실행 중입니다 ^(Port %PORT2%^).
)
echo.

:: 2. 가상환경 활성화
IF EXIST "venv" (
    call venv\Scripts\activate
)

:: 3. 인덱서 수동 실행
REM 아래 실행 코드를 상황에 맞게 수정하여 사용하세요!
python indexer_max.py -b trs -f

:: 4. 이 스크립트가 띄운 Llama.cpp 서버만 자동 종료
echo.
if "%STARTED_PORT1%"=="1" (
    echo [EXIT] GPU 0 Llama.cpp 서버 종료 중 ^(Port %PORT1%^)...
    powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT1% -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }"
    taskkill /FI "WINDOWTITLE eq Llama.cpp - BGE-M3 GPU 0*" /T /F >nul 2>&1
)
if "%STARTED_PORT2%"=="1" (
    echo [EXIT] GPU 1 Llama.cpp 서버 종료 중 ^(Port %PORT2%^)...
    powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %PORT2% -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }"
    taskkill /FI "WINDOWTITLE eq Llama.cpp - BGE-M3 GPU 1*" /T /F >nul 2>&1
)

echo.
echo [DONE] 작업이 완료되었습니다.
pause
