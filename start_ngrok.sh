#!/usr/bin/env bash
# 启动 ngrok 隧道，把本地 8000 端口暴露到公网
# 用法：NGROK_AUTHTOKEN=<你的token> bash start_ngrok.sh
# token 只通过环境变量传入，不写入任何文件
set -e
cd "$(dirname "$0")"

NGROK="./tools/ngrok.exe"

if [ -z "$NGROK_AUTHTOKEN" ]; then
  echo "错误：请先设置 NGROK_AUTHTOKEN 环境变量"
  echo "  export NGROK_AUTHTOKEN=2xxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
  exit 1
fi

if [ ! -f "$NGROK" ]; then
  echo "错误：找不到 $NGROK，请先下载 ngrok 客户端"
  exit 1
fi

mkdir -p logs
rm -f logs/ngrok.log

echo "启动 ngrok 隧道，指向本地 8000 端口..."
# 环境变量 NGROK_AUTHTOKEN 会被 ngrok v3 自动读取，无需写全局配置
# 用子shell后台方式（Git Bash 下 nohup 无法正常执行 .exe）
("$NGROK" http 127.0.0.1:8000 --log=stdout > logs/ngrok.log 2>&1 &)

sleep 8

echo ""
echo "=== 公网地址 ==="
URL=$(grep -oE 'https://[a-zA-Z0-9.-]+\.ngrok(-free)?\.app' logs/ngrok.log | head -1)
echo "$URL"
[ -n "$URL" ] && echo "$URL" > logs/ngrok_url.txt

echo ""
echo "=== 日志尾部 ==="
tail -12 logs/ngrok.log
