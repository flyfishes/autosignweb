#!/usr/bin/env bash
# pinggy 公网隧道自动重连 + 自动同步 .env（解决免费隧道 60 分钟过期问题）
#
# 用法（需保持窗口/后台常驻）：
#   bash start_tunnel_auto.sh
#
# 每次重连会拿到新的公网地址，脚本自动写入 .env 的 RELAY_TEMP_PUBLIC_URLS，
# 通知/中转链接会用测速选出的最快可达地址（_BASE_CACHE 有 5 分钟缓存，
# 最多 5 分钟后自动切到新地址；必要时重启服务可立即刷新）。
set -u
cd "$(dirname "$0")" || exit 1
mkdir -p logs

# Pinggy 可能需要空密码回车，使用 SSH_ASKPASS 自动应答
ASKPASS="$PWD/logs/relay_ssh_askpass.sh"
printf '#!/bin/sh\necho\n' > "$ASKPASS"
chmod 700 "$ASKPASS" 2>/dev/null || true

# 自动选择 Python 环境：项目 .venv -> uv -> 系统 python/python3
PY_CMD=()
if [ -f ".venv/Scripts/python.exe" ]; then
    PY_CMD=(".venv/Scripts/python.exe")
elif [ -x ".venv/bin/python" ]; then
    PY_CMD=(".venv/bin/python")
elif command -v uv >/dev/null 2>&1; then
    PY_CMD=(uv run python)
elif command -v python >/dev/null 2>&1; then
    PY_CMD=(python)
elif command -v python3 >/dev/null 2>&1; then
    PY_CMD=(python3)
fi

if [ ${#PY_CMD[@]} -gt 0 ]; then
    echo "[INFO] Python 命令：${PY_CMD[*]}"
else
    echo "[WARN] 未找到 Python/uv"
fi

while true; do
    echo "[$(date '+%H:%M:%S')] 建立 pinggy 隧道（-> 127.0.0.1:8000）..."
    : > logs/pinggy_auto.log
    DISPLAY=:0 SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force \
        ssh -T -p 443 -R0:127.0.0.1:8000 \
        -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
        -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
        -o ConnectTimeout=10 -o ExitOnForwardFailure=yes \
        -o PubkeyAuthentication=no -o NumberOfPasswordPrompts=1 \
        free.pinggy.io > logs/pinggy_auto.log 2>&1 < /dev/null &
    SSHPID=$!

    URLS=""
    for _ in $(seq 1 30); do
        URLS=$(grep -oE 'https://[a-zA-Z0-9.-]+\.(free\.pinggy\.net|run\.pinggy-free\.link)' \
               logs/pinggy_auto.log | sort -u | paste -sd, - | sed 's/,/, /g')
        [ -n "$URLS" ] && break
        sleep 1
    done

    if [ -n "$URLS" ]; then
        if [ ${#PY_CMD[@]} -gt 0 ]; then
            "${PY_CMD[@]}" - "$URLS" <<'PYEOF'
import re
import sys
from pathlib import Path

line = "RELAY_TEMP_PUBLIC_URLS=" + sys.argv[1]
p = Path(".env")
text = p.read_text(encoding="utf-8") if p.exists() else ""
if re.search(r"^RELAY_TEMP_PUBLIC_URLS=.*$", text, re.M):
    text = re.sub(r"^RELAY_TEMP_PUBLIC_URLS=.*$", line, text, flags=re.M)
else:
    text = text.rstrip()
    if text:
        text += "\n"
    text += line + "\n"
p.write_text(text, encoding="utf-8")
print("已同步 .env ->", line)
PYEOF
        else
            echo "[WARN] 未找到 Python/uv，无法自动更新 .env，请手动写入："
            echo "RELAY_TEMP_PUBLIC_URLS=$URLS"
        fi
        echo "[$(date '+%H:%M:%S')] 隧道地址：$URLS"
    else
        echo "[$(date '+%H:%M:%S')] 未获取到地址，日志尾部："
        tail -8 logs/pinggy_auto.log
    fi

    wait "$SSHPID"
    echo "[$(date '+%H:%M:%S')] 隧道断开，5 秒后重连..."
    sleep 5
done
