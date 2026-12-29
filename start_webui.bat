@echo off
chcp 65001 >nul
title GameSight 控制台

cd /d "%~dp0"

rem Input injection into elevated games requires GameSight at the same integrity level.
rem Relaunch this bootstrap with RunAs before touching the existing service port.
set "GAMESIGHT_BOOTSTRAP=%~f0"
set "GAMESIGHT_ROOT=%~dp0"
powershell -NoProfile -Command "if ((New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 0 } else { exit 1 }" >nul 2>nul
if errorlevel 1 (
    echo [权限] GameSight 需要管理员权限以控制管理员权限运行的游戏。
    echo [权限] 请在接下来的 UAC 窗口中选择“是”...
    powershell -NoProfile -Command "try { Start-Process -FilePath $env:GAMESIGHT_BOOTSTRAP -Verb RunAs -WorkingDirectory $env:GAMESIGHT_ROOT -ErrorAction Stop; exit 0 } catch { exit 1 }"
    if errorlevel 1 (
        echo [错误] 未获得管理员权限，GameSight 未启动。
        pause
        exit /b 1
    )
    exit /b 0
)

set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
set "FORCE_COLOR=1"
set "CLICOLOR_FORCE=1"
set "PYTHONUNBUFFERED=1"

echo ===================================================
echo             GameSight 本地自动化控制台
echo ===================================================
echo.

echo [1/4] 检查并清理端口 8787 旧进程...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8787 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }" >nul 2>nul

echo [2/4] 检查前端资源...
if not exist "%~dp0webui\dist\index.html" (
    echo [提示] 正在打包前端静态资源...
    pushd "%~dp0webui"
    call npm run build
    popd
)

echo [3/4] 同步 Python 依赖（uv）...
set "UV="
for /f "delims=" %%i in ('where uv 2^>nul') do if not defined UV set "UV=%%i"
if defined UV (
    rem 按 pyproject.toml + uv.lock 同步 .venv；没有 .venv 时会自动建好（Python 也由 uv 下载）
    "%UV%" sync --frozen
    if errorlevel 1 echo [提示] 依赖同步失败（可能是 MCP 进程占用了文件），先用现有环境启动
) else (
    echo [提示] 没找到 uv，跳过依赖同步。安装: https://docs.astral.sh/uv/
)

echo [4/4] 正在启动 GameSight Web 控制台...
echo.
echo ===================================================
echo   访问地址: http://127.0.0.1:8787 (服务就绪后自动打开，不用输口令)
echo   按 Ctrl+C 或直接关闭本窗口可停止服务
echo ===================================================
echo.

set "GAMESIGHT_OPEN_BROWSER=1"
set "GAMESIGHT_MANAGED_BY_BAT=1"
set "GAMESIGHT_CRASHES=0"

:run_service
if exist "%~dp0.venv\Scripts\gamesight-web.exe" (
    "%~dp0.venv\Scripts\gamesight-web.exe"
) else if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "from gamesight.web.app import run; run()"
) else (
    python -c "from gamesight.web.app import run; run()"
)

set "GAMESIGHT_EXIT=%ERRORLEVEL%"

rem Negative codes are native crashes; -1073741510 is Ctrl+C. Give up after 5 in one run.
if %GAMESIGHT_EXIT% LSS 0 if not "%GAMESIGHT_EXIT%"=="-1073741510" (
    set /a GAMESIGHT_CRASHES+=1
    goto :crashed
)

if "%GAMESIGHT_EXIT%"=="75" (
    echo.
    echo ===================================================
    echo [重启] 收到 WebUI 重启指令，正在快速重新启动服务...
    echo ===================================================
    set "GAMESIGHT_OPEN_BROWSER=0"
    timeout /t 1 /nobreak >nul
    goto :run_service
)

echo.
echo [提示] 服务已停止。
pause
exit /b

:crashed
if %GAMESIGHT_CRASHES% GTR 5 (
    echo [错误] 服务连续崩溃，已停止自动重启，错误码 %GAMESIGHT_EXIT%。
    pause
    exit /b 1
)
echo [重启] 服务意外崩溃，错误码 %GAMESIGHT_EXIT%，2 秒后自动重新启动...
set "GAMESIGHT_OPEN_BROWSER=0"
timeout /t 2 /nobreak >nul
goto :run_service
