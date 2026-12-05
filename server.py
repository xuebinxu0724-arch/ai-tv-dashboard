#!/usr/bin/env python3
"""
AI TV Display Server — 专为小米电视 + Mac 局域网打造的零依赖 AI 信息大屏服务端

功能：
- GET  /                   -> 小米电视 16:9 信息大屏 (SSE 实时推送)
- GET  /remote             -> 手机 / Mac 遥控端 (AI 提问、任务管理、视图切换)
- GET  /api/state          -> 获取完整大屏状态 (简报、任务、对话、模式、局域网地址)
- GET  /api/events         -> SSE 实时事件流
- POST /api/chat           -> 提问 AI (自动调用 Gemini / OpenAI 兼容接口)
- POST /api/push           -> 命令行 / Agent 直接向电视推送播报卡片
- POST /api/tasks          -> 新增或更新任务进度 (按 id 幂等更新)
- DELETE /api/tasks/<id>   -> 删除指定任务
- POST /api/mode           -> 切换大屏模式 (overview | news | chat)
- POST /api/news/refresh   -> 立即刷新最新每日简报
"""

from __future__ import annotations

import json
import os
import queue
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
ENV_FILE = Path.home() / ".ai-tv-dashboard.env"


def load_local_env() -> None:
    """从 ~/.ai-tv-dashboard.env 自动加载本机密钥与配置（不覆盖已有环境变量）。"""
    if not ENV_FILE.is_file():
        return
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and not os.environ.get(k):
                os.environ[k] = v
    except OSError as exc:
        print(f"[env] 读取 {ENV_FILE} 失败: {exc}")


load_local_env()

HOST = os.environ.get("TV_HOST", "0.0.0.0")
PORT = int(os.environ.get("TV_PORT", "8765"))
NEWS_REPO = os.environ.get("NEWS_REPO", "xuebinxu0724-arch/musk-jensen-daily-news")
NEWS_LOCAL_DIR = os.environ.get("NEWS_LOCAL_DIR", "")
NEWS_REFRESH_SECONDS = int(os.environ.get("NEWS_REFRESH_SECONDS", "900"))

TZ_CST = timezone(timedelta(hours=8))


def now_cst_str() -> str:
    return datetime.now(TZ_CST).strftime("%Y-%m-%d %H:%M:%S")


def now_hm_str() -> str:
    return datetime.now(TZ_CST).strftime("%H:%M")


import subprocess


def detect_lan_ip() -> str:
    """探测本机在局域网中的真实 IPv4 地址（macOS 优先读 en0/en1，避免代理 TUN 虚拟网卡干扰）。"""
    for iface in ("en0", "en1"):
        try:
            out = subprocess.check_output(
                ["ipconfig", "getifaddr", iface],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            ).strip()
            if out and not out.startswith("127.") and not out.startswith("198.18."):
                return out
        except Exception:
            pass

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        s.close()
    return "127.0.0.1"


def clean_md_links(text: str) -> str:
    """将 Markdown 链接 [来源](url) 清理为大屏易读纯文本。"""
    text = re.sub(r"\s*\[来源\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    return text.strip()


def parse_daily_report(markdown: str, date_str: str) -> dict[str, Any]:
    """解析 musk-jensen-daily-news 生成的每日简报 Markdown。"""
    lines = markdown.splitlines()
    title = f"马斯克 & 黄仁勋 每日动态简报（{date_str}）"
    generated_at = ""
    item_count = ""
    short_title = ""
    summary_text = ""
    video_url = ""
    youtube_url = ""

    highlights: list[str] = []
    musk_items: list[dict[str, str]] = []
    jensen_items: list[dict[str, str]] = []
    insight = ""

    section = ""
    subsection = ""
    in_code_block = False

    for raw_line in lines:
        line = raw_line.strip()

        if line.startswith("```"):
            in_code_block = not in_code_block
            continue

        if in_code_block:
            if section == "wechat" and line:
                summary_text = (summary_text + " " + line).strip()
            continue

        if line.startswith("# "):
            title = line[2:].strip()
            continue

        if line.startswith("- **生成时间**："):
            generated_at = line.split("：", 1)[1].strip()
        elif line.startswith("- **抓取条数**："):
            item_count = line.split("：", 1)[1].strip()
        elif line.startswith("- **短标题**："):
            short_title = line.split("：", 1)[1].strip()
        elif "竖屏配音短视频" in line:
            m = re.search(r"\((https?://[^)]+)\)", line)
            if m:
                video_url = m.group(1)
        elif "YouTube Shorts" in line:
            m = re.search(r"\((https?://[^)]+)\)", line)
            if m:
                youtube_url = m.group(1)

        if line.startswith("## "):
            heading = line[3:].strip()
            subsection = ""
            if "视频号" in heading:
                section = "wechat"
            elif "今日核心要点" in heading:
                section = "highlights"
            elif "马斯克" in heading:
                section = "musk"
            elif "黄仁勋" in heading:
                section = "jensen"
            elif "关联观察" in heading:
                section = "insight"
            else:
                section = "other"
            continue

        if line.startswith("### "):
            subsection = line[4:].strip()
            continue

        if section == "highlights" and line.startswith("- "):
            highlights.append(clean_md_links(line[2:]))
        elif section == "musk" and line.startswith("- "):
            musk_items.append({"tag": subsection or "马斯克", "text": clean_md_links(line[2:])})
        elif section == "jensen" and line.startswith("- "):
            jensen_items.append({"tag": subsection or "英伟达", "text": clean_md_links(line[2:])})
        elif section == "insight" and line and not line.startswith("---"):
            insight = (insight + " " + clean_md_links(line)).strip()

    return {
        "date": date_str,
        "title": title,
        "short_title": short_title or title,
        "summary_text": summary_text,
        "generated_at": generated_at or date_str,
        "item_count": item_count,
        "video_url": video_url,
        "youtube_url": youtube_url,
        "highlights": highlights,
        "musk": musk_items,
        "jensen": jensen_items,
        "insight": insight,
        "fetched_at": now_cst_str(),
    }


def fetch_latest_news() -> dict[str, Any] | None:
    """优先从本地仓库目录读取最新简报，否则从 GitHub 拉取最新 reports/YYYY-MM-DD.md。"""
    # 1. 尝试本地仓库目录
    candidate_dirs = []
    if NEWS_LOCAL_DIR:
        candidate_dirs.append(Path(NEWS_LOCAL_DIR).expanduser())
    candidate_dirs.extend([
        Path("/home/antigravity/xuebinxu0724-arch/musk-jensen-daily-news"),
        Path.home() / "musk-jensen-daily-news",
        Path.home() / "Projects" / "musk-jensen-daily-news",
    ])
    for repo_dir in candidate_dirs:
        reports_dir = repo_dir / "reports"
        if reports_dir.is_dir():
            md_files = sorted(reports_dir.glob("20*.md"), reverse=True)
            if md_files:
                latest = md_files[0]
                return parse_daily_report(latest.read_text(encoding="utf-8"), latest.stem)

    # 2. 从 GitHub API 列出 reports 目录并拉取最新文件
    headers = {"User-Agent": "AI-TV-Dashboard/1.0", "Accept": "application/vnd.github+json"}
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    api_url = f"https://api.github.com/repos/{NEWS_REPO}/contents/reports"
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        md_items = [
            it for it in items
            if isinstance(it, dict) and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", it.get("name", ""))
        ]
        md_items.sort(key=lambda x: x["name"], reverse=True)
        if md_items:
            latest_item = md_items[0]
            raw_url = latest_item.get("download_url") or (
                f"https://raw.githubusercontent.com/{NEWS_REPO}/main/reports/{latest_item['name']}"
            )
            req2 = urllib.request.Request(raw_url, headers={"User-Agent": "AI-TV-Dashboard/1.0"})
            with urllib.request.urlopen(req2, timeout=15) as resp2:
                md_text = resp2.read().decode("utf-8")
            return parse_daily_report(md_text, latest_item["name"].removesuffix(".md"))
    except Exception as exc:
        print(f"[news] GitHub 拉取失败: {exc}")

    return None


def call_ai_model(prompt: str, context_news: dict[str, Any] | None) -> tuple[str, str]:
    """
    调用 AI 模型回答问题。
    自动按环境变量选择：
      1) GEMINI_API_KEY (默认模型 gemini-2.5-flash)
      2) OPENAI_API_KEY (+ 可选 OPENAI_BASE_URL / AI_MODEL)
    """
    system_prompt = (
        "你是部署在用户客厅小米电视上的个人 AI 助理。请用简洁、结构清晰、适合电视 3 米远距阅读的中文回答，"
        "尽量控制在 120~220 字以内，善用短句与要点列表。"
    )
    if context_news and context_news.get("highlights"):
        news_ctx = "\n".join(f"- {h}" for h in context_news["highlights"][:5])
        system_prompt += f"\n\n附：今日简报（{context_news.get('date', '')}）核心要点供参考：\n{news_ctx}"

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    ai_provider = os.environ.get("AI_PROVIDER", "").strip().lower()

    use_gemini = (ai_provider == "gemini") or (not ai_provider and bool(gemini_key))
    use_openai = (ai_provider == "openai") or (not use_gemini and bool(openai_key))

    if use_gemini and gemini_key:
        model = os.environ.get("AI_MODEL", "gemini-2.5-flash").strip()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(gemini_key)}"
        )
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.6, "maxOutputTokens": 600},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            return (text or "（模型未返回内容）", f"Gemini · {model}")
        except Exception as exc:
            return (f"调用 Gemini 失败：{exc}（若在国内网络，启动前请先执行 pon 开启代理）", "系统提示")

    if use_openai and openai_key:
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("AI_MODEL", "gpt-4o-mini").strip()
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.6,
            "max_tokens": 600,
        }
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {openai_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"].strip()
            return (text, f"AI · {model}")
        except Exception as exc:
            return (f"调用 OpenAI 兼容接口失败：{exc}", "系统提示")

    # 未配置 API Key 时的本地演示响应
    if context_news and any(k in prompt for k in ("新闻", "简报", "今天", "英伟达", "马斯克", "特斯拉")):
        bullets = "\n".join(f"• {h}" for h in context_news.get("highlights", [])[:3])
        return (
            f"今日简报（{context_news.get('date', '')}）重点如下：\n{bullets}\n\n"
            "提示：启动服务前设置环境变量 GEMINI_API_KEY 或 OPENAI_API_KEY 即可解锁完整自由对话。",
            "本地简报模式",
        )

    return (
        "已收到你的大屏消息！当前未检测到 GEMINI_API_KEY / OPENAI_API_KEY，因此处于本地广播模式。\n"
        "在 Mac 终端执行：export GEMINI_API_KEY='你的Key' && python3 server.py 即可启用实时 AI 问答。",
        "本地模式",
    )


class DashboardStore:
    """线程安全的大屏状态存储与 SSE 广播中心。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue[str]] = set()
        self.lan_ip = detect_lan_ip()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.state = self._load_or_init()

    def _default_state(self) -> dict[str, Any]:
        return {
            "mode": "overview",  # overview | news | chat
            "news": {
                "date": datetime.now(TZ_CST).strftime("%Y-%m-%d"),
                "title": "正在拉取今日简报...",
                "short_title": "等待连接 GitHub 简报源",
                "summary_text": "",
                "generated_at": now_cst_str(),
                "item_count": "",
                "video_url": "",
                "youtube_url": "",
                "highlights": ["请稍候，服务正在自动同步最新每日科技简报。"],
                "musk": [],
                "jensen": [],
                "insight": "",
                "fetched_at": now_cst_str(),
            },
            "tasks": [
                {
                    "id": "icloud-backup",
                    "title": "iCloud 照片增量归档 → Google Drive",
                    "status": "done",
                    "progress": 100,
                    "detail": "25,269 项已校验同步 · 零空间增量模式待命中",
                    "updated_at": now_hm_str(),
                },
                {
                    "id": "daily-news",
                    "title": "马斯克 & 黄仁勋每日简报流水线",
                    "status": "done",
                    "progress": 100,
                    "detail": "GitHub Actions 每晚 21:38 自动抓取 + 短视频发布",
                    "updated_at": now_hm_str(),
                },
                {
                    "id": "tv-display",
                    "title": "小米电视 AI 信息大屏局域网同步",
                    "status": "running",
                    "progress": 85,
                    "detail": "SSE 实时通道已就绪 · 支持手机遥控与 CLI 推送",
                    "updated_at": now_hm_str(),
                },
            ],
            "messages": [
                {
                    "id": str(uuid.uuid4())[:8],
                    "role": "assistant",
                    "sender": "AI 大屏管家",
                    "content": "小米电视 AI 信息大屏已上线。你可以用手机或 Mac 打开遥控页提问，或通过命令行一键推送任务进度与通知。",
                    "time": now_hm_str(),
                }
            ],
            "display": {
                "scale": 0.75,
                "overscan": 0,
            },
            "banner": None,
        }

    def _load_or_init(self) -> dict[str, Any]:
        if STATE_FILE.exists():
            try:
                saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                base = self._default_state()
                base.update(saved)
                return base
            except Exception:
                pass
        return self._default_state()

    def _save(self) -> None:
        try:
            STATE_FILE.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"[store] 保存状态失败: {exc}")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = json.loads(json.dumps(self.state))
            snap["server"] = {
                "lan_ip": self.lan_ip,
                "port": PORT,
                "tv_url": f"http://{self.lan_ip}:{PORT}",
                "remote_url": f"http://{self.lan_ip}:{PORT}/remote",
                "ui_version": 3,
                "ai_ready": bool(
                    os.environ.get("GEMINI_API_KEY", "").strip()
                    or os.environ.get("OPENAI_API_KEY", "").strip()
                ),
            }
            return snap

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def broadcast(self, event: str = "state") -> None:
        payload = json.dumps(self.snapshot(), ensure_ascii=False)
        msg = f"event: {event}\ndata: {payload}\n\n"
        with self._lock:
            dead = []
            for q in self._subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("overview", "news", "chat"):
            mode = "overview"
        with self._lock:
            self.state["mode"] = mode
            self._save()
        self.broadcast()
        return self.snapshot()

    def set_display(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            disp = dict(self.state.get("display") or {"scale": 0.75, "overscan": 0})
            if "scale" in payload:
                try:
                    disp["scale"] = round(max(0.50, min(1.30, float(payload["scale"]))), 2)
                except (TypeError, ValueError):
                    pass
            if "overscan" in payload:
                try:
                    disp["overscan"] = max(0, min(60, int(payload["overscan"])))
                except (TypeError, ValueError):
                    pass
            self.state["display"] = disp
            self._save()
        self.broadcast()
        return disp

    def update_news(self, news_data: dict[str, Any]) -> None:
        with self._lock:
            self.state["news"] = news_data
            self._save()
        self.broadcast()

    def upsert_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("id") or str(uuid.uuid4())[:8]).strip()
        title = str(payload.get("title") or "未命名任务").strip()
        status = str(payload.get("status") or "running").strip()
        if status not in ("running", "done", "queued", "error"):
            status = "running"
        try:
            progress = max(0, min(100, int(payload.get("progress", 0))))
        except (TypeError, ValueError):
            progress = 0
        if status == "done" and "progress" not in payload:
            progress = 100
        detail = str(payload.get("detail") or "").strip()

        task_obj = {
            "id": task_id,
            "title": title,
            "status": status,
            "progress": progress,
            "detail": detail,
            "updated_at": now_hm_str(),
        }

        with self._lock:
            tasks = self.state.setdefault("tasks", [])
            replaced = False
            for idx, existing in enumerate(tasks):
                if existing.get("id") == task_id:
                    tasks[idx] = task_obj
                    replaced = True
                    break
            if not replaced:
                tasks.insert(0, task_obj)
            self.state["tasks"] = tasks[:12]
            self._save()
        self.broadcast()
        return task_obj

    def delete_task(self, task_id: str) -> bool:
        with self._lock:
            tasks = self.state.get("tasks", [])
            new_tasks = [t for t in tasks if t.get("id") != task_id]
            changed = len(new_tasks) != len(tasks)
            if changed:
                self.state["tasks"] = new_tasks
                self._save()
        if changed:
            self.broadcast()
        return changed

    def add_message(self, role: str, sender: str, content: str) -> dict[str, Any]:
        msg = {
            "id": str(uuid.uuid4())[:8],
            "role": role,
            "sender": sender,
            "content": content.strip(),
            "time": now_hm_str(),
        }
        with self._lock:
            msgs = self.state.setdefault("messages", [])
            msgs.append(msg)
            self.state["messages"] = msgs[-24:]
            self._save()
        self.broadcast()
        return msg

    def clear_messages(self) -> None:
        with self._lock:
            self.state["messages"] = [
                {
                    "id": str(uuid.uuid4())[:8],
                    "role": "assistant",
                    "sender": "AI 大屏管家",
                    "content": "对话已清空。随时用手机遥控页或终端命令继续向大屏发消息。",
                    "time": now_hm_str(),
                }
            ]
            self._save()
        self.broadcast()


STORE = DashboardStore()


def refresh_news_worker() -> None:
    """后台定时刷新新闻简报。"""
    while True:
        data = fetch_latest_news()
        if data:
            STORE.update_news(data)
            print(f"[news] 已同步简报: {data['date']} ({len(data['highlights'])} 条要点)")
        time.sleep(NEWS_REFRESH_SECONDS)


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # 保持终端日志清爽
        print(f"[{now_hm_str()}] {self.address_string()} {format % args}")

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str = "text/html; charset=utf-8") -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 2_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/tv", "/index.html"):
            self._send_file(STATIC_DIR / "tv.html")
            return
        if path in ("/remote", "/remote.html"):
            self._send_file(STATIC_DIR / "remote.html")
            return
        if path == "/api/state":
            self._send_json(STORE.snapshot())
            return
        if path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = STORE.subscribe()
            try:
                init_payload = json.dumps(STORE.snapshot(), ensure_ascii=False)
                self.wfile.write(f"event: state\ndata: {init_payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=20)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                STORE.unsubscribe(q)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/mode":
            mode = str(body.get("mode", "overview"))
            self._send_json(STORE.set_mode(mode))
            return

        if path == "/api/display":
            disp = STORE.set_display(body)
            self._send_json({"ok": True, "display": disp})
            return

        if path == "/api/tasks":
            task = STORE.upsert_task(body)
            self._send_json({"ok": True, "task": task})
            return

        if path == "/api/push":
            content = str(body.get("content") or body.get("message") or "").strip()
            sender = str(body.get("sender") or "Mac 推送").strip()
            role = str(body.get("role") or "assistant").strip()
            if not content:
                self._send_json({"ok": False, "error": "content is required"}, status=400)
                return
            msg = STORE.add_message(role, sender, content)
            self._send_json({"ok": True, "message": msg})
            return

        if path == "/api/chat":
            prompt = str(body.get("prompt") or "").strip()
            sender = str(body.get("sender") or "我").strip()
            if not prompt:
                self._send_json({"ok": False, "error": "prompt is required"}, status=400)
                return
            user_msg = STORE.add_message("user", sender, prompt)
            news_ctx = STORE.snapshot().get("news")
            reply_text, model_label = call_ai_model(prompt, news_ctx)
            ai_msg = STORE.add_message("assistant", model_label, reply_text)
            self._send_json({"ok": True, "user": user_msg, "assistant": ai_msg})
            return

        if path == "/api/chat/clear":
            STORE.clear_messages()
            self._send_json({"ok": True})
            return

        if path == "/api/news/refresh":
            data = fetch_latest_news()
            if data:
                STORE.update_news(data)
                self._send_json({"ok": True, "date": data["date"]})
            else:
                self._send_json({"ok": False, "error": "未能拉取简报，请检查网络或代理"}, status=502)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/tasks/"):
            task_id = urllib.parse.unquote(path.removeprefix("/api/tasks/"))
            deleted = STORE.delete_task(task_id)
            self._send_json({"ok": deleted})
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def main() -> None:
    threading.Thread(target=refresh_news_worker, daemon=True).start()

    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    lan_ip = STORE.lan_ip
    print("=" * 60)
    print("  AI TV Display 服务端已启动")
    print(f"  小米电视浏览器打开 : http://{lan_ip}:{PORT}")
    print(f"  手机 / Mac 遥控端  : http://{lan_ip}:{PORT}/remote")
    print("=" * 60)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
