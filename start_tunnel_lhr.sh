#!/usr/bin/env bash
# localhost.run 自动重连隧道（cloudflared 429 时的可靠替代）
# 用法：bash start_tunnel_lhr.sh
# 隧道 URL 会输出到 logs/localhost_run_full.log，并自动写入 .env 的 RELAY_PUBLIC_BASE_URLS；
# 主服务会动态读取 .env 的最新隧道地址，无需重启服务（候选地址变化时自动重新测速）。

cd "$(dirname "$0")" || exit 1
mkdir -p logs

PY=""
if command -v python >/dev/null 2>&1; then
    PY="python"
elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
fi

SSHPID=""
cleanup() {
    echo
    if [ -n "$SSHPID" ]; then
        kill "$SSHPID" 2>/dev/null || true
    fi
    exit 0
}
trap cleanup INT TERM

echo "启动 localhost.run 自动重连隧道（目标 127.0.0.1:8000）..."
echo "公网地址写入 logs/localhost_run_full.log，并自动同步到 .env"
echo "按 Ctrl+C 停止"

while true; do
    if command -v curl >/dev/null 2>&1; then
        CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:8000/api/health || true)
        if [ "$CODE" != "200" ]; then
            echo "[WARN] 本地 127.0.0.1:8000 未正常响应（HTTP ${CODE:-000}），请确认已启动：python -m autosignweb.main"
        fi
    fi

    echo "[$(date '+%H:%M:%S')] 建立 SSH 隧道（127.0.0.1:8000）..."
    : > logs/localhost_run_full.log
    ssh -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null \
        -o IdentityFile=/dev/null \
        -o BatchMode=yes \
        -o PreferredAuthentications=none \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -o ExitOnForwardFailure=yes \
        -R 80:127.0.0.1:8000 \
        nokey@localhost.run > logs/localhost_run_full.log 2>&1 &
    SSHPID=$!

    URLS=""
    for _ in $(seq 1 30); do
        URLS=$(grep -oE 'https://[a-zA-Z0-9.-]+\.(lhr\.life|serveousercontent\.com)' \
               logs/localhost_run_full.log | sort -u | paste -sd, - | sed 's/,/, /g')
        [ -n "$URLS" ] && break
        sleep 1
    done

    if [ -n "$URLS" ]; then
        echo "[$(date '+%H:%M:%S')] 隧道地址：$URLS"
        if [ -n "$PY" ]; then
            "$PY" - "$URLS" <<'PYEOF'
import re
import sys
from pathlib import Path

line = "RELAY_PUBLIC_BASE_URLS=" + sys.argv[1]
p = Path(".env")
text = p.read_text(encoding="utf-8") if p.exists() else ""
if re.search(r"^RELAY_PUBLIC_BASE_URLS=.*$", text, re.M):
    text = re.sub(r"^RELAY_PUBLIC_BASE_URLS=.*$", line, text, flags=re.M)
else:
    text = text.rstrip()
    if text:
        text += "\n"
    text += line + "\n"
p.write_text(text, encoding="utf-8")
print("已同步 .env ->", line)
PYEOF
        else
            echo "[WARN] 未找到 python，请手动将以下配置写入 .env："
            echo "RELAY_PUBLIC_BASE_URLS=$URLS"
        fi
    else
        echo "[WARN] 未解析到公网地址，日志尾部："
        tail -8 logs/localhost_run_full.log
    fi

    wait "$SSHPID"
    echo "[$(date '+%H:%M:%S')] 隧道断开，5 秒后重连..."
    sleep 5
done
