#!/usr/bin/env python3
"""
AI TV Display Server — 专为小米电视 + Mac 局域网打造的零依赖全能 AI 信息大屏服务端

6 大电视显示模式：
- overview : 总览大屏（天气/行情/代理灯 + 每日简报 + 任务/日程 + AI 对话）
- news     : 全屏科技简报阅读模式
- chat     : 全屏 AI 对话流模式
- frame    : 客厅电子相框 + 极简巨幕时钟（支持本地目录与手机上传照片轮播）
- video    : 每日 60 秒科技简报配音短视频频道（Mac 代理缓存 + 局域网 Range 秒播）
- focus    : 巨幕番茄专注倒计时 + 今日日程看板
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from widgets import (
    ensure_daily_video,
    fetch_daily_hanzi,
    fetch_ics_events,
    fetch_quotes,
    fetch_weather,
    get_mac_health,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
VIDEO_CACHE_DIR = DATA_DIR / "videos"
HANZI_CACHE_DIR = DATA_DIR / "hanzi"
STATE_FILE = DATA_DIR / "state.json"
ENV_FILE = Path.home() / ".ai-tv-dashboard.env"
OMNIHAN_ENV_FILE = Path.home() / ".omnihan.env"


def _load_env_path(path: Path) -> None:
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and not os.environ.get(k):
                os.environ[k] = v
    except OSError as exc:
        print(f"[env] 读取 {path} 失败: {exc}")


def load_local_env() -> None:
    """从 ~/.ai-tv-dashboard.env 与 ~/.omnihan.env 自动加载本机密钥与配置（不覆盖已有环境变量）。"""
    _load_env_path(ENV_FILE)
    _load_env_path(OMNIHAN_ENV_FILE)


load_local_env()

HOST = os.environ.get("TV_HOST", "0.0.0.0")
PORT = int(os.environ.get("TV_PORT", "8765"))
NEWS_REPO = os.environ.get("NEWS_REPO", "xuebinxu0724-arch/musk-jensen-daily-news")
NEWS_LOCAL_DIR = os.environ.get("NEWS_LOCAL_DIR", "")
NEWS_REFRESH_SECONDS = int(os.environ.get("NEWS_REFRESH_SECONDS", "900"))
WIDGETS_REFRESH_SECONDS = int(os.environ.get("WIDGETS_REFRESH_SECONDS", "600"))
DEFAULT_CITY = os.environ.get("WEATHER_CITY", "上海")
STOCK_SYMBOLS = [
    s.strip() for s in os.environ.get("STOCK_SYMBOLS", "NVDA,TSLA,AAPL,BTC-USD").split(",") if s.strip()
]
PHOTOS_DIR = Path(os.environ.get("PHOTOS_DIR", str(Path.home() / "Pictures" / "TV_Frame"))).expanduser()
GCAL_ICS_URL = os.environ.get("GCAL_ICS_URL", "").strip()
OMNIHAN_URL = os.environ.get("OMNIHAN_URL", "https://omnihan-958324863992.us-central1.run.app").strip()
OMNIHAN_ACCESS_CODE = os.environ.get("OMNIHAN_ACCESS_CODE", "").strip()

VALID_MODES = ("overview", "news", "chat", "frame", "video", "focus", "hanzi")
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
UI_VERSION = 7
TZ_CST = timezone(timedelta(hours=8))


def now_cst_str() -> str:
    return datetime.now(TZ_CST).strftime("%Y-%m-%d %H:%M:%S")


def now_hm_str() -> str:
    return datetime.now(TZ_CST).strftime("%H:%M")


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
    text = re.sub(r"\s*\[来源\]\([^)]+\)", "", text)
    text = re.sub(r"\s*信源：.*$", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = text.replace("`", "").replace("\\$", "$")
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


def _split_tag_and_body(raw_bullet: str, default_tag: str) -> dict[str, str]:
    cleaned = clean_md_links(raw_bullet)
    for sep in ("：", ": "):
        if sep in cleaned:
            left, right = cleaned.split(sep, 1)
            if 1 <= len(left.strip()) <= 34 and right.strip():
                return {"tag": left.strip(), "text": right.strip()}
    return {"tag": default_tag, "text": cleaned}


def parse_silicon_valley_ai_report(markdown: str, date_str: str) -> dict[str, Any]:
    """解析 silicon-valley-ai-YYYY-MM-DD.md 每日硅谷 AI 前沿情报。"""
    title = f"硅谷 AI 前沿每日情报（{date_str}）"
    highlights: list[str] = []
    models: list[dict[str, str]] = []
    voices: list[dict[str, str]] = []
    ecosystem: list[dict[str, str]] = []
    insight_parts: list[str] = []

    section = ""
    current_entry: dict[str, str] | None = None

    for raw_line in markdown.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped == "---":
            continue
        if stripped.startswith("# "):
            title = clean_md_links(stripped[2:].strip())
            continue
        if stripped.startswith("## "):
            heading = stripped[3:].strip()
            current_entry = None
            if "速览" in heading or "要点" in heading:
                section = "highlights"
            elif "新模型" in heading or "技术发布" in heading:
                section = "models"
            elif "高管" in heading or "关键人物" in heading or "发言" in heading:
                section = "voices"
            elif "商业生态" in heading or "算力" in heading or "战略" in heading:
                section = "ecosystem"
            elif "分析师观察" in heading or "Takeaways" in heading:
                section = "insight"
            else:
                section = "other"
            continue

        is_indented = raw_line.startswith("  ") or raw_line.startswith("\t")
        if section == "highlights" and stripped.startswith("- "):
            highlights.append(clean_md_links(stripped[2:]))
        elif section in ("models", "voices", "ecosystem") and stripped.startswith("- "):
            target_list = models if section == "models" else (voices if section == "voices" else ecosystem)
            default_tag = "模型发布" if section == "models" else ("高管观点" if section == "voices" else "产业生态")
            if is_indented and current_entry is not None:
                sub = clean_md_links(stripped[2:])
                if sub and not sub.startswith("信源"):
                    current_entry["text"] = (current_entry["text"] + " · " + sub).strip(" ·")
            else:
                entry = _split_tag_and_body(stripped[2:], default_tag)
                target_list.append(entry)
                current_entry = entry
        elif section == "insight":
            line_txt = clean_md_links(stripped[2:] if stripped.startswith("- ") else stripped)
            if line_txt:
                insight_parts.append(line_txt)

    short_title = title
    if highlights:
        first_hl = highlights[0]
        short_title = first_hl.split("：", 1)[0] if "：" in first_hl else first_hl[:42]

    video_url = (
        f"https://github.com/{NEWS_REPO}/releases/download/"
        f"silicon-valley-ai-daily/silicon_valley_ai_daily_{date_str}.mp4"
    )
    return {
        "date": date_str,
        "title": title,
        "short_title": short_title,
        "generated_at": date_str,
        "item_count": f"{len(highlights) + len(models) + len(voices) + len(ecosystem)} 条情报",
        "video_url": video_url,
        "highlights": highlights,
        "models": models,
        "voices": voices,
        "ecosystem": ecosystem,
        "insight": "\n\n".join(insight_parts) if insight_parts else ("；".join(highlights[:3]) if highlights else ""),
        "fetched_at": now_cst_str(),
    }


def fetch_latest_ai_news() -> dict[str, Any] | None:
    """优先从本地目录读取最新 silicon-valley-ai-YYYY-MM-DD.md，否则从 GitHub 拉取。"""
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
            md_files = sorted(reports_dir.glob("silicon-valley-ai-20*.md"), reverse=True)
            if md_files:
                latest = md_files[0]
                date_str = latest.stem.removeprefix("silicon-valley-ai-")
                return parse_silicon_valley_ai_report(latest.read_text(encoding="utf-8"), date_str)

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
            if isinstance(it, dict) and re.fullmatch(r"silicon-valley-ai-\d{4}-\d{2}-\d{2}\.md", it.get("name", ""))
        ]
        md_items.sort(key=lambda x: x["name"], reverse=True)
        if md_items:
            latest_item = md_items[0]
            name = latest_item["name"]
            raw_url = latest_item.get("download_url") or (
                f"https://raw.githubusercontent.com/{NEWS_REPO}/main/reports/{name}"
            )
            req2 = urllib.request.Request(raw_url, headers={"User-Agent": "AI-TV-Dashboard/1.0"})
            with urllib.request.urlopen(req2, timeout=15) as resp2:
                md_text = resp2.read().decode("utf-8")
            date_str = name.removeprefix("silicon-valley-ai-").removesuffix(".md")
            return parse_silicon_valley_ai_report(md_text, date_str)
    except Exception as exc:
        print(f"[ai_news] GitHub 拉取失败: {exc}")

    return None


def list_frame_photos() -> list[str]:
    """列出相框目录中的图片文件名（按最新修改时间排序）。"""
    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    files = [
        p for p in PHOTOS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in PHOTO_EXTS and not p.name.startswith(".")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [p.name for p in files[:60]]


def call_ai_model(prompt: str, context_news: dict[str, Any] | None) -> tuple[str, str]:
    """调用 Gemini 或 OpenAI 兼容接口回答问题。"""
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
            return (f"调用 Gemini 失败：{exc}", "系统提示")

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

    if context_news and any(k in prompt for k in ("新闻", "简报", "今天", "英伟达", "马斯克", "特斯拉")):
        bullets = "\n".join(f"• {h}" for h in context_news.get("highlights", [])[:3])
        return (
            f"今日简报（{context_news.get('date', '')}）重点如下：\n{bullets}\n\n"
            "提示：终端执行 tv-key 填入 GEMINI_API_KEY 并 tv-restart 即可开启自由 AI 问答。",
            "本地简报模式",
        )

    return (
        "已收到消息！终端执行 tv-key 填入 GEMINI_API_KEY 或 OPENAI_API_KEY，再执行 tv-restart 即可解锁实时 AI 对话。",
        "本地模式",
    )


class DashboardStore:
    """线程安全的大屏状态存储与 SSE 广播中心。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue[str]] = set()
        self.lan_ip = detect_lan_ip()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        VIDEO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
        self.state = self._load_or_init()

    def _default_state(self) -> dict[str, Any]:
        return {
            "mode": "overview",
            "active_feed": "ai",
            "weather_city": DEFAULT_CITY,
            "weather": None,
            "quotes": [],
            "health": get_mac_health(),
            "video": {
                "ready": False,
                "date": "",
                "size_mb": 0,
                "downloading": False,
            },
            "ai_video": {
                "ready": False,
                "date": "",
                "size_mb": 0,
                "downloading": False,
            },
            "agenda": [
                {"id": "ag-1", "time": "09:30", "title": "查看今日 AI 科技简报与持仓动态", "source": "manual"},
                {"id": "ag-2", "time": "21:38", "title": "马斯克 & 黄仁勋每日简报短视频自动发布", "source": "manual"},
                {"id": "ag-3", "time": "22:30", "title": "硅谷 AI 前沿每日情报 & 80秒视频自动发布", "source": "manual"},
            ],
            "gcal_agenda": [],
            "timer": {
                "running": False,
                "label": "深度专注",
                "duration_sec": 1500,
                "remaining_sec": 1500,
                "end_ts": 0.0,
            },
            "ai_news": {
                "date": datetime.now(TZ_CST).strftime("%Y-%m-%d"),
                "title": "正在拉取硅谷 AI 前沿每日情报...",
                "short_title": "等待同步硅谷 AI 前沿早报",
                "generated_at": now_cst_str(),
                "item_count": "",
                "video_url": "",
                "highlights": ["请稍候，服务正在自动同步最新《硅谷 AI 前沿每日情报》。"],
                "models": [],
                "voices": [],
                "ecosystem": [],
                "insight": "",
                "fetched_at": now_cst_str(),
            },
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
                    "id": "silicon-valley-ai",
                    "title": "硅谷 AI 前沿每日早报 & 80秒视频流水线",
                    "status": "done",
                    "progress": 100,
                    "detail": "每晚 22:30 自动生成早报、渲染视频、同步 Drive 与 YouTube",
                    "updated_at": now_hm_str(),
                },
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
            ],
            "messages": [
                {
                    "id": str(uuid.uuid4())[:8],
                    "role": "assistant",
                    "sender": "AI 大屏管家",
                    "content": "全能 AI 电视大屏已就绪：已支持天气行情、每日简报、短视频频道、电子相框与专注倒计时。",
                    "time": now_hm_str(),
                }
            ],
            "display": {
                "scale": 1.0,
                "overscan": 0,
            },
        }

    def _load_or_init(self) -> dict[str, Any]:
        base = self._default_state()
        if STATE_FILE.exists():
            try:
                saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                for k, v in saved.items():
                    base[k] = v
            except Exception:
                pass
        return base

    def _save(self) -> None:
        try:
            STATE_FILE.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"[store] 保存状态失败: {exc}")

    def _compute_timer(self, timer: dict[str, Any]) -> dict[str, Any]:
        t = dict(timer)
        if t.get("running") and t.get("end_ts"):
            rem = max(0, int(round(float(t["end_ts"]) - time.time())))
            t["remaining_sec"] = rem
            if rem <= 0:
                t["running"] = False
                t["end_ts"] = 0.0
        return t

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = json.loads(json.dumps(self.state))
            snap["timer"] = self._compute_timer(snap.get("timer") or {})
            snap["health"] = get_mac_health()
            # 合并手工日程与 Google Calendar 日程
            merged_agenda = list(snap.get("gcal_agenda") or []) + list(snap.get("agenda") or [])
            snap["agenda_merged"] = merged_agenda[:10]
            snap["photos"] = list_frame_photos()
            snap["server"] = {
                "lan_ip": self.lan_ip,
                "port": PORT,
                "tv_url": f"http://{self.lan_ip}:{PORT}",
                "remote_url": f"http://{self.lan_ip}:{PORT}/remote",
                "photos_dir": str(PHOTOS_DIR),
                "ui_version": UI_VERSION,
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
        if mode not in VALID_MODES:
            mode = "overview"
        with self._lock:
            self.state["mode"] = mode
            self._save()
        self.broadcast()
        return self.snapshot()

    def set_display(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            disp = dict(self.state.get("display") or {"scale": 1.0, "overscan": 0})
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

    def set_weather_city(self, city: str) -> dict[str, Any] | None:
        city = city.strip() or DEFAULT_CITY
        with self._lock:
            self.state["weather_city"] = city
            self._save()
        w = fetch_weather(city)
        if w:
            with self._lock:
                self.state["weather"] = w
                self._save()
        self.broadcast()
        return w

    def update_widgets(self, weather: dict[str, Any] | None, quotes: list[dict[str, Any]], gcal: list[dict[str, Any]]) -> None:
        with self._lock:
            if weather:
                self.state["weather"] = weather
            if quotes:
                self.state["quotes"] = quotes
            if gcal is not None:
                self.state["gcal_agenda"] = gcal
            self._save()
        self.broadcast()

    def set_hanzi(self, hanzi_data: dict[str, Any] | None) -> dict[str, Any] | None:
        if not hanzi_data:
            return None
        with self._lock:
            self.state["hanzi"] = hanzi_data
            self._save()
        self.broadcast()
        return hanzi_data

    def update_news(self, news_data: dict[str, Any]) -> None:
        with self._lock:
            self.state["news"] = news_data
            self._save()
        self.broadcast()

    def update_ai_news(self, ai_news_data: dict[str, Any]) -> None:
        with self._lock:
            self.state["ai_news"] = ai_news_data
            self._save()
        self.broadcast()

    def set_active_feed(self, feed: str) -> dict[str, Any]:
        if feed not in ("ai", "musk_jensen"):
            return {"ok": False, "error": "feed must be ai or musk_jensen"}
        with self._lock:
            self.state["active_feed"] = feed
            self._save()
        self.broadcast()
        return {"ok": True, "active_feed": feed}

    def set_video_status(
        self,
        ready: bool,
        date_str: str = "",
        size_mb: float = 0.0,
        downloading: bool = False,
        feed: str = "musk_jensen",
    ) -> None:
        key = "ai_video" if feed == "ai" else "video"
        with self._lock:
            self.state[key] = {
                "ready": ready,
                "date": date_str,
                "size_mb": round(size_mb, 1),
                "downloading": downloading,
            }
            self._save()
        self.broadcast()

    def get_cached_video_path(self, feed: str = "musk_jensen") -> Path | None:
        with self._lock:
            if feed == "ai":
                date_str = str((self.state.get("ai_news") or {}).get("date") or "")
            else:
                date_str = str((self.state.get("news") or {}).get("date") or "")
        if feed == "ai":
            if date_str:
                p = VIDEO_CACHE_DIR / f"sv-ai-{date_str}.mp4"
                if p.is_file() and p.stat().st_size > 100_000:
                    return p
            mp4s = sorted(VIDEO_CACHE_DIR.glob("sv-ai-20*.mp4"), reverse=True)
            return mp4s[0] if mp4s else None
        if date_str:
            p = VIDEO_CACHE_DIR / f"{date_str}.mp4"
            if p.is_file() and p.stat().st_size > 100_000:
                return p
        mp4s = sorted(VIDEO_CACHE_DIR.glob("20*.mp4"), reverse=True)
        return mp4s[0] if mp4s else None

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

    def add_agenda(self, time_str: str, title: str) -> dict[str, Any]:
        item = {
            "id": "ag-" + str(uuid.uuid4())[:6],
            "time": time_str.strip() or now_hm_str(),
            "title": title.strip(),
            "source": "manual",
        }
        with self._lock:
            items = self.state.setdefault("agenda", [])
            items.append(item)
            items.sort(key=lambda x: x.get("time", ""))
            self.state["agenda"] = items[:12]
            self._save()
        self.broadcast()
        return item

    def delete_agenda(self, item_id: str) -> bool:
        with self._lock:
            items = self.state.get("agenda", [])
            new_items = [x for x in items if x.get("id") != item_id]
            changed = len(new_items) != len(items)
            if changed:
                self.state["agenda"] = new_items
                self._save()
        if changed:
            self.broadcast()
        return changed

    def control_timer(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "start").strip().lower()
        with self._lock:
            t = self._compute_timer(self.state.get("timer") or {})
            if "label" in payload and str(payload["label"]).strip():
                t["label"] = str(payload["label"]).strip()
            if action == "start":
                if "minutes" in payload:
                    mins = max(1, min(180, int(payload["minutes"])))
                    t["duration_sec"] = mins * 60
                    t["remaining_sec"] = mins * 60
                elif t.get("remaining_sec", 0) <= 0:
                    t["remaining_sec"] = int(t.get("duration_sec") or 1500)
                t["running"] = True
                t["end_ts"] = time.time() + int(t["remaining_sec"])
            elif action == "pause":
                t["running"] = False
                t["end_ts"] = 0.0
            elif action == "reset":
                mins = max(1, min(180, int(payload.get("minutes", int(t.get("duration_sec", 1500) / 60)))))
                t["duration_sec"] = mins * 60
                t["remaining_sec"] = mins * 60
                t["running"] = False
                t["end_ts"] = 0.0
            self.state["timer"] = t
            self._save()
        self.broadcast()
        return t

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


def _prepare_single_video_async(feed: str) -> None:
    snap = STORE.snapshot()
    news = (snap.get("ai_news") if feed == "ai" else snap.get("news")) or {}
    video_url = str(news.get("video_url") or "")
    date_str = str(news.get("date") or "")
    if not video_url or not date_str:
        return
    cache_key = f"sv-ai-{date_str}" if feed == "ai" else date_str
    cached = STORE.get_cached_video_path(feed=feed)
    if cached and cached.stem == cache_key:
        STORE.set_video_status(True, date_str, cached.stat().st_size / (1024 * 1024), False, feed=feed)
        return

    def _run() -> None:
        STORE.set_video_status(False, date_str, 0.0, True, feed=feed)
        path = ensure_daily_video(video_url, cache_key, VIDEO_CACHE_DIR)
        if path:
            size_mb = path.stat().st_size / (1024 * 1024)
            STORE.set_video_status(True, date_str, size_mb, False, feed=feed)
            print(f"[video:{feed}] 已缓存每日简报视频: {path.name} ({size_mb:.1f} MB)")
        else:
            STORE.set_video_status(False, date_str, 0.0, False, feed=feed)

    threading.Thread(target=_run, daemon=True).start()


def prepare_latest_video_async() -> None:
    """后台缓存双频道每日简报短视频 MP4（硅谷 AI 80 秒视频 + 马斯克 & 黄仁勋 60 秒视频）。"""
    _prepare_single_video_async("ai")
    _prepare_single_video_async("musk_jensen")


def refresh_news_worker() -> None:
    while True:
        ai_data = fetch_latest_ai_news()
        if ai_data:
            STORE.update_ai_news(ai_data)
            print(f"[ai_news] 已同步硅谷 AI 早报: {ai_data['date']} ({len(ai_data['highlights'])} 条速览)")
        data = fetch_latest_news()
        if data:
            STORE.update_news(data)
            print(f"[news] 已同步简报: {data['date']} ({len(data['highlights'])} 条要点)")
        if ai_data or data:
            prepare_latest_video_async()
        time.sleep(NEWS_REFRESH_SECONDS)


def refresh_hanzi_once(char: str = "", offset: int | None = None) -> dict[str, Any] | None:
    cur = STORE.state.get("hanzi") or {}
    use_offset = int(cur.get("offset") or 0) if offset is None else int(offset)
    data = fetch_daily_hanzi(
        HANZI_CACHE_DIR,
        OMNIHAN_URL,
        OMNIHAN_ACCESS_CODE,
        char=char,
        offset=use_offset,
    )
    if data:
        STORE.set_hanzi(data)
    return data


def refresh_widgets_once() -> None:
    city = str(STORE.state.get("weather_city") or DEFAULT_CITY)
    weather = fetch_weather(city)
    quotes = fetch_quotes(STOCK_SYMBOLS)
    gcal = fetch_ics_events(GCAL_ICS_URL) if GCAL_ICS_URL else []
    STORE.update_widgets(weather, quotes, gcal)
    cur_h = STORE.state.get("hanzi") or {}
    today_str = datetime.now(TZ_CST).strftime("%Y-%m-%d")
    if not cur_h.get("char") or (not cur_h.get("custom_char") and cur_h.get("date") != today_str):
        refresh_hanzi_once(char="", offset=0)


def refresh_widgets_worker() -> None:
    while True:
        try:
            refresh_widgets_once()
        except Exception as exc:
            print(f"[widgets] 刷新失败: {exc}")
        time.sleep(WIDGETS_REFRESH_SECONDS)


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{now_hm_str()}] {self.address_string()} {format % args}")

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str = "text/html; charset=utf-8", cache: bool = False) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _send_range_video(self, path: Path) -> None:
        """支持 HTTP Range (206 Partial Content) 流式播放，让 Android 6.0 电视秒播 MP4。"""
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Video not cached yet")
            return
        file_size = path.stat().st_size
        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), file_size - 1)
                if start >= file_size:
                    self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    return
                status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        with path.open("rb") as fp:
            fp.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fp.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
                remaining -= len(chunk)

    def _read_json_body(self, max_bytes: int = 12_000_000) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > max_bytes:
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
        if path == "/api/photos":
            self._send_json({"photos": list_frame_photos(), "dir": str(PHOTOS_DIR)})
            return
        if path == "/api/hanzi/strip.png":
            strip_path = HANZI_CACHE_DIR / "strip.png"
            if strip_path.is_file():
                self._send_file(strip_path, content_type="image/png", cache=False)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Hanzi strip not cached yet")
            return
        if path.startswith("/photos/"):
            name = Path(urllib.parse.unquote(path.removeprefix("/photos/"))).name
            target = PHOTOS_DIR / name
            if target.is_file() and target.suffix.lower() in PHOTO_EXTS:
                ctype = mimetypes.guess_type(target.name)[0] or "image/jpeg"
                self._send_file(target, content_type=ctype, cache=True)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Photo not found")
            return
        if path == "/api/video/latest":
            qs = urllib.parse.parse_qs(parsed.query)
            feed = (qs.get("feed") or ["ai"])[0].strip()
            if feed not in ("ai", "musk_jensen"):
                feed = "ai"
            vp = STORE.get_cached_video_path(feed=feed)
            if vp:
                self._send_range_video(vp)
            else:
                _prepare_single_video_async(feed)
                self.send_error(HTTPStatus.NOT_FOUND, "Video caching in progress")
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
            if mode == "video":
                prepare_latest_video_async()
            elif mode == "hanzi" and not (STORE.state.get("hanzi") or {}).get("char"):
                threading.Thread(target=refresh_hanzi_once, daemon=True).start()
            self._send_json(STORE.set_mode(mode))
            return

        if path == "/api/hanzi":
            action = str(body.get("action") or "").strip().lower()
            custom_char = str(body.get("char") or "").strip()
            cur_h = STORE.state.get("hanzi") or {}
            cur_off = int(cur_h.get("offset") or 0)
            if custom_char:
                data = refresh_hanzi_once(char=custom_char, offset=0)
            elif action == "next":
                data = refresh_hanzi_once(char="", offset=cur_off + 1)
            elif action == "prev":
                data = refresh_hanzi_once(char="", offset=cur_off - 1)
            else:
                data = refresh_hanzi_once(char="", offset=0)
            if body.get("switch_mode"):
                STORE.set_mode("hanzi")
            self._send_json({"ok": bool(data), "hanzi": data})
            return

        if path == "/api/feed":
            feed = str(body.get("feed", "ai")).strip()
            self._send_json(STORE.set_active_feed(feed))
            return

        if path == "/api/display":
            disp = STORE.set_display(body)
            self._send_json({"ok": True, "display": disp})
            return

        if path == "/api/weather":
            city = str(body.get("city") or DEFAULT_CITY)
            w = STORE.set_weather_city(city)
            self._send_json({"ok": bool(w), "weather": w})
            return

        if path == "/api/widgets/refresh":
            threading.Thread(target=refresh_widgets_once, daemon=True).start()
            self._send_json({"ok": True})
            return

        if path == "/api/video/prepare":
            prepare_latest_video_async()
            self._send_json({"ok": True})
            return

        if path == "/api/timer":
            t = STORE.control_timer(body)
            if body.get("switch_mode"):
                STORE.set_mode("focus")
            self._send_json({"ok": True, "timer": t})
            return

        if path == "/api/agenda":
            title = str(body.get("title") or "").strip()
            time_str = str(body.get("time") or now_hm_str()).strip()
            if not title:
                self._send_json({"ok": False, "error": "title is required"}, status=400)
                return
            item = STORE.add_agenda(time_str, title)
            self._send_json({"ok": True, "item": item})
            return

        if path == "/api/photos/upload":
            filename = Path(str(body.get("filename") or f"photo_{int(time.time())}.jpg")).name
            data_url = str(body.get("data") or "")
            if "," in data_url:
                data_url = data_url.split(",", 1)[1]
            ext = Path(filename).suffix.lower()
            if ext not in PHOTO_EXTS:
                ext = ".jpg"
            safe_name = f"{datetime.now(TZ_CST).strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:4]}{ext}"
            try:
                raw_bytes = base64.b64decode(data_url)
                if len(raw_bytes) < 200:
                    raise ValueError("empty image")
                PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
                (PHOTOS_DIR / safe_name).write_bytes(raw_bytes)
                STORE.broadcast()
                self._send_json({"ok": True, "filename": safe_name})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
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
            ai_data = fetch_latest_ai_news()
            data = fetch_latest_news()
            if ai_data:
                STORE.update_ai_news(ai_data)
            if data:
                STORE.update_news(data)
            if ai_data or data:
                prepare_latest_video_async()
                self._send_json({
                    "ok": True,
                    "date": (ai_data or data)["date"],
                    "ai_date": ai_data["date"] if ai_data else "",
                    "musk_date": data["date"] if data else "",
                })
            else:
                self._send_json({"ok": False, "error": "未能拉取简报，请检查网络或代理"}, status=502)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/tasks/"):
            task_id = urllib.parse.unquote(path.removeprefix("/api/tasks/"))
            self._send_json({"ok": STORE.delete_task(task_id)})
            return
        if path.startswith("/api/agenda/"):
            item_id = urllib.parse.unquote(path.removeprefix("/api/agenda/"))
            self._send_json({"ok": STORE.delete_agenda(item_id)})
            return
        if path.startswith("/api/photos/"):
            name = Path(urllib.parse.unquote(path.removeprefix("/api/photos/"))).name
            target = PHOTOS_DIR / name
            if target.is_file():
                try:
                    target.unlink()
                    STORE.broadcast()
                    self._send_json({"ok": True})
                    return
                except OSError:
                    pass
            self._send_json({"ok": False}, status=404)
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def main() -> None:
    threading.Thread(target=refresh_news_worker, daemon=True).start()
    threading.Thread(target=refresh_widgets_worker, daemon=True).start()

    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    lan_ip = STORE.lan_ip
    print("=" * 60)
    print("  AI TV Display 全能大屏服务端已启动 (v5)")
    print(f"  小米电视浏览器打开 : http://{lan_ip}:{PORT}")
    print(f"  手机 / Mac 遥控端  : http://{lan_ip}:{PORT}/remote")
    print(f"  电子相框照片目录   : {PHOTOS_DIR}")
    print("=" * 60)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
