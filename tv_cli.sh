#!/usr/bin/env bash
# 小米电视 AI 大屏快捷控制脚本（供 Mac 终端 / 自动化脚本调用）
# 用法：
#   ./tv_cli.sh push "备份已完成，共同步 120 张新照片"
#   ./tv_cli.sh task backup-photos "iCloud 照片增量归档" 65 "正在上传 2026/2026-12..."
#   ./tv_cli.sh mode news
#   ./tv_cli.sh open 192.168.1.88        # 通过 ADB 让小米电视直接打开大屏

set -euo pipefail

SERVER_URL="${TV_SERVER_URL:-http://127.0.0.1:8765}"
CMD="${1:-help}"
shift || true

case "$CMD" in
  push)
    MSG="${1:-}"
    SENDER="${2:-Mac 终端}"
    curl --noproxy '*' -sS -X POST "${SERVER_URL}/api/push" \
      -H "Content-Type: application/json" \
      -d "$(python3 -c 'import json,sys; print(json.dumps({"content": sys.argv[1], "sender": sys.argv[2]}))' "$MSG" "$SENDER")"
    echo ""
    ;;
  task)
    ID="${1:-custom}"
    TITLE="${2:-后台任务}"
    PROGRESS="${3:-50}"
    DETAIL="${4:-执行中}"
    STATUS="running"
    if [ "$PROGRESS" -ge 100 ] 2>/dev/null; then STATUS="done"; fi
    curl --noproxy '*' -sS -X POST "${SERVER_URL}/api/tasks" \
      -H "Content-Type: application/json" \
      -d "$(python3 -c 'import json,sys; print(json.dumps({"id":sys.argv[1],"title":sys.argv[2],"progress":int(sys.argv[3]),"detail":sys.argv[4],"status":sys.argv[5]}))' "$ID" "$TITLE" "$PROGRESS" "$DETAIL" "$STATUS")"
    echo ""
    ;;
  mode)
    MODE="${1:-overview}"
    curl --noproxy '*' -sS -X POST "${SERVER_URL}/api/mode" \
      -H "Content-Type: application/json" \
      -d "{\"mode\":\"${MODE}\"}" >/dev/null
    echo "已切换电视大屏模式 -> ${MODE}"
    ;;
  hanzi)
    ARG="${1:-today}"
    if [ "$ARG" = "next" ] || [ "$ARG" = "prev" ] || [ "$ARG" = "today" ]; then
      curl --noproxy '*' -sS -X POST "${SERVER_URL}/api/hanzi" \
        -H "Content-Type: application/json" \
        -d "{\"action\":\"${ARG}\",\"switch_mode\":true}"
    else
      curl --noproxy '*' -sS -X POST "${SERVER_URL}/api/hanzi" \
        -H "Content-Type: application/json" \
        -d "$(python3 -c 'import json,sys; print(json.dumps({"char": sys.argv[1], "switch_mode": True}))' "$ARG")"
    fi
    echo ""
    ;;
  open)
    TV_IP="${1:-${TV_IP:-192.168.0.114}}"
    MAC_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || python3 -c 'import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(("8.8.8.8",80)); print(s.getsockname()[0]); s.close()')"
    TARGET_URL="http://${MAC_IP}:${TV_PORT:-8765}"
    echo "连接小米电视 ${TV_IP}:5555 并打开大屏 ${TARGET_URL} ..."
    adb connect "${TV_IP}:5555"
    adb -s "${TV_IP}:5555" shell am start -a android.intent.action.VIEW -d "${TARGET_URL}" com.phlox.tvwebbrowser \
      || adb -s "${TV_IP}:5555" shell am start -a android.intent.action.VIEW -d "${TARGET_URL}"
    ;;
  *)
    cat <<EOF
小米电视 AI 信息大屏 CLI 工具
用法：
  ./tv_cli.sh push "<消息内容>" [发送者]
  ./tv_cli.sh task <任务ID> "<标题>" <进度0-100> "<说明>"
  ./tv_cli.sh mode <overview|news|chat|frame|video|focus|hanzi>
  ./tv_cli.sh hanzi [汉字|next|today]  # 投影万字识每日一字七体演变上电视
  ./tv_cli.sh open <小米电视局域网IP>   # 需电视开启 ADB 调试
EOF
    ;;
esac
