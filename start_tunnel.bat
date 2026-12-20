@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo   自动签到系统 - 中转站启动脚本
echo ============================================
echo.

set PY=C:\Users\Nemoo\.workbuddy\binaries\python\envs\default\Scripts\python.exe

echo [1/2] 启动 Web 服务 (端口 8000)...
start "autosign-server" cmd /c ""%PY%" -m autosignweb.main > logs\server.log 2>&1"
timeout /t 4 >nul

echo [2/2] 启动 cloudflared 公网隧道...
echo.
echo 隧道启动后，请在窗口日志中查找类似公网地址：
echo   https://xxxx-xxxx-xxxx.trycloudflare.com
echo.
echo 中转站完整地址格式：
echo   https://你的公网地址/relay/task/任务ID?token=你的RELAY_TOKEN
echo.
echo 若出现 429 限流，请稍后重试，或改用备用隧道（见 README）。
echo.

tools\cloudflared.exe tunnel --no-autoupdate --url http://127.0.0.1:8000
pause
