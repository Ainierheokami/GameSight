@echo off
chcp 65001 >nul
title GameSight 控制台

cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

echo ===================================================
echo             GameSight 本地自动化控制台
echo ===================================================
echo.

echo [1/3] 检查并清理端口 8787 旧进程...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8787 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }" >nul 2>nul

echo [2/3] 检查前端资源...
if not exist "%~dp0webui\dist\index.html" (
    echo [提示] 正在打包前端静态资源...
    pushd "%~dp0webui"
    call npm run build
    popd
)

echo [3/3] 正在启动 GameSight Web 控制台...
echo.
echo ===================================================
echo   访问地址: http://127.0.0.1:8787
echo   按 Ctrl+C 或直接关闭本窗口可停止服务
echo ===================================================
echo.

start "" "http://127.0.0.1:8787"

if exist "%~dp0.venv\Scripts\gamesight-web.exe" (
    "%~dp0.venv\Scripts\gamesight-web.exe"
) else if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "from gamesight.web.app import run; run()"
) else (
    python -c "from gamesight.web.app import run; run()"
)

echo.
echo [提示] 服务已停止。
pause
