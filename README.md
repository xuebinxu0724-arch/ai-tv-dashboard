# 小米电视 AI 信息大屏（AI TV Display）

专为 **MacBook Pro + 小米电视（同局域网）** 打造的零依赖 AI 信息大屏系统：

- **自动同步每日简报**：自动拉取 `xuebinxu0724-arch/musk-jensen-daily-news` 最新日报（今日核心要点 / 马斯克动态 / 黄仁勋动态 / 关联观察），每 15 分钟自动刷新。
- **实时任务进度看板**：支持在手机遥控页或通过 Mac 脚本（`tv_cli.sh`）实时汇报后台任务进度（如 iCloud 备份、Agent 任务等）。
- **AI 对话与大屏播报**：手机/Mac 打开 `/remote` 发问，小米电视通过 SSE 毫秒级实时呈现 AI 回答（免去电视遥控器打字烦恼）。
- **100% 离线可用 + 零第三方依赖**：纯 Python 3 标准库 + 原生 HTML/CSS/JS，无任何外网 CDN 依赖，小米电视内置浏览器即可流畅全屏显示。

## 1. 在 Mac 上启动（1 条命令）

```bash
# 如需连接 GitHub / Gemini API，先开启你的终端代理（pon），并可选配置 API Key
pon
export GEMINI_API_KEY="你的Gemini_API_Key"   # 可选；也支持 OPENAI_API_KEY + OPENAI_BASE_URL
python3 server.py
```

启动后终端会直接打印两个局域网地址：
- **小米电视打开**：`http://<Mac局域网IP>:8765`
- **手机 / Mac 遥控端**：`http://<Mac局域网IP>:8765/remote`

## 2. 小米电视如何全屏打开

- **方式 A（最简单）**：打开小米电视自带浏览器（或应用商店装的电视浏览器），输入 `http://<Mac局域网IP>:8765` 并设为书签/主页。遥控器 `1/2/3` 切模式、`←/→` 切简报栏目。
- **方式 B（ADB 一键唤醒，免遥控器输网址）**：
  1. 电视「设置 → 关于」连按「产品型号」开开发者模式 →「账号与安全」开启 **ADB 调试**。
  2. Mac 安装 `brew install android-platform-tools`，然后执行：
     ```bash
     ./tv_cli.sh open <小米电视局域网IP>
     ```

## 3. 从 Mac 命令行 / 自动化脚本实时推送到电视

```bash
# 推送一条播报到电视大屏
./tv_cli.sh push "iCloud 照片今日增量备份完成，新增 42 张照片。" "照片备份助手"

# 更新任务进度条（按 task_id 幂等更新）
./tv_cli.sh task backup-photos "iCloud 照片增量归档" 65 "正在上传 2026/2026-12..."
./tv_cli.sh task backup-photos "iCloud 照片增量归档" 100 "全部校验通过"

# 切换电视大屏模式（overview | news | chat）
./tv_cli.sh mode news
```

## 4. 开机后台常驻（macOS LaunchAgent）

将以下内容保存为 `~/Library/LaunchAgents/com.xu.ai-tv-dashboard.plist`（把路径与 Key 按需替换），执行 `launchctl load -w ~/Library/LaunchAgents/com.xu.ai-tv-dashboard.plist` 即可开机自动后台运行：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.xu.ai-tv-dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/Users/YOUR_USERNAME/ai-tv-dashboard/server.py</string>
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
```
