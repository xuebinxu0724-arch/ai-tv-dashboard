#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$HOME/ai-tv-dashboard"
PLIST="$HOME/Library/LaunchAgents/com.xu.ai-tv-dashboard.plist"
ENV_FILE="$HOME/.ai-tv-dashboard.env"
ZSHRC="$HOME/.zshrc"
TV_IP="${1:-192.168.0.114}"

if [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<'EOF'
# 小米电视 AI 信息大屏本机密钥配置（仅本机可读，不会同步到 Git）
# 填入任意一个即可开启大屏实时 AI 对话，保存后在终端执行 tv-restart 生效

# 方案 1：Google Gemini（推荐）
# GEMINI_API_KEY=你的GeminiKey
# AI_MODEL=gemini-2.5-flash

# 方案 2：OpenAI / DeepSeek / OpenRouter 兼容接口
# OPENAI_API_KEY=你的Key
# OPENAI_BASE_URL=https://api.deepseek.com/v1
# AI_MODEL=deepseek-chat
EOF
  chmod 600 "$ENV_FILE"
  echo "已创建本机密钥配置文件: $ENV_FILE (权限 600)"
fi

pkill -f "$APP_DIR/server.py" 2>/dev/null || true
launchctl unload "$PLIST" 2>/dev/null || true

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.xu.ai-tv-dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${APP_DIR}/server.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HTTP_PROXY</key>
    <string>http://127.0.0.1:15236</string>
    <key>HTTPS_PROXY</key>
    <string>http://127.0.0.1:15236</string>
    <key>NO_PROXY</key>
    <string>localhost,127.0.0.1,192.168.0.0/16</string>
    <key>TV_PORT</key>
    <string>8765</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/ai-tv-dashboard.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/ai-tv-dashboard.err</string>
</dict>
</plist>
EOF

launchctl load -w "$PLIST"

MARKER="# >>> ai-tv-dashboard shortcuts >>>"
if ! grep -q "$MARKER" "$ZSHRC" 2>/dev/null; then
  cat >> "$ZSHRC" <<EOF

$MARKER
export XIAOMI_TV_IP="${TV_IP}"
tv-open() { "$HOME/ai-tv-dashboard/tv_cli.sh" open "\${1:-\$XIAOMI_TV_IP}"; }
tv-push() { "$HOME/ai-tv-dashboard/tv_cli.sh" push "\$@"; }
tv-task() { "$HOME/ai-tv-dashboard/tv_cli.sh" task "\$@"; }
tv-mode() { "$HOME/ai-tv-dashboard/tv_cli.sh" mode "\$@"; }
tv-restart() { launchctl kickstart -k "gui/\$(id -u)/com.xu.ai-tv-dashboard" && echo "AI 大屏服务已重启"; }
tv-key() { open -a TextEdit "$HOME/.ai-tv-dashboard.env"; }
# <<< ai-tv-dashboard shortcuts <<<
EOF
  echo "已写入终端快捷命令到 ~/.zshrc (tv-open / tv-push / tv-task / tv-mode / tv-restart / tv-key)"
fi

sleep 2
MAC_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo 127.0.0.1)"
if curl --noproxy '*' -sS "http://127.0.0.1:8765/api/state" >/dev/null; then
  echo "✅ LaunchAgent 后台服务运行正常！(Python: ${PYTHON_BIN})"
else
  echo "⚠️ 端口 8765 暂未响应，错误日志如下："
  tail -n 20 /tmp/ai-tv-dashboard.err || true
fi
echo "电视大屏地址 : http://${MAC_IP}:8765"
echo "手机遥控地址 : http://${MAC_IP}:8765/remote"
echo "密钥配置文件 : ${ENV_FILE}"
