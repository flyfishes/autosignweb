#!/usr/bin/env bash
# localhost.run 自动重连隧道（cloudflared 429 时的可靠替代）
# 用法：bash start_tunnel_lhr.sh
# 隧道URL会输出到 logs/localhost_run.log，每次重连会更换

cd "$(dirname "$0")" || exit 1
mkdir -p logs

echo "启动 localhost.run 自动重连隧道（目标 127.0.0.1:8000）..."
echo "公网地址写入 logs/localhost_run.log，请用 grep 'https://' 查看"
echo "按 Ctrl+C 停止"

while true; do
    echo "[$(date '+%H:%M:%S')] 建立 SSH 隧道..."
    ssh -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null \
        -o IdentityFile=/dev/null \
        -o BatchMode=yes \
        -o PreferredAuthentications=none \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -o ExitOnForwardFailure=yes \
        -R 80:localhost:8000 \
        nokey@localhost.run 2>&1 | tee -a logs/localhost_run_full.log
    echo "[$(date '+%H:%M:%S')] 隧道断开，5秒后重连..."
    sleep 5
done
